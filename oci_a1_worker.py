import datetime
import json
import os
import pathlib
import random
import signal
import sys
import time
import urllib.parse
import urllib.request
from typing import Any

import oci

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
CONFIG_FILE = SCRIPT_DIR / "config.json"
COMBINED_LOG_FILE = SCRIPT_DIR / "oci_a1_launcher.log"
WINNER_LOCK_FILE = SCRIPT_DIR / "winner.lock"

SHAPE = "VM.Standard.A1.Flex"
TELEGRAM_429_COOLDOWN = 900

running = True


def _handle_stop(signum, frame):
    global running
    running = False
    sys.exit(0)


signal.signal(signal.SIGINT, _handle_stop)
signal.signal(signal.SIGTERM, _handle_stop)


def load_app_config() -> dict[str, Any]:
    if not CONFIG_FILE.exists():
        raise FileNotFoundError(
            f"Missing {CONFIG_FILE}. Copy config.example.json to config.json and configure it first."
        )
    return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))


def send_telegram(token: str, chat_id: str, html_text: str) -> None:
    if not token or not chat_id:
        return
    try:
        data = urllib.parse.urlencode(
            {"chat_id": chat_id, "text": html_text, "parse_mode": "HTML"}
        ).encode("utf-8")
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data=data,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15):
            pass
    except Exception:
        pass


def claim_winner(worker_name: str, instance_id: str) -> bool:
    payload = json.dumps(
        {
            "worker": worker_name,
            "instance_id": instance_id,
            "pid": os.getpid(),
            "timestamp": datetime.datetime.now().isoformat(),
        }
    )
    try:
        fd = os.open(str(WINNER_LOCK_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
        return True
    except FileExistsError:
        return False


def winner_exists() -> bool:
    return WINNER_LOCK_FILE.exists()


def resolve_ssh_public_key(cfg: dict[str, Any]) -> str:
    configured = str(cfg.get("ssh_public_key_path", "")).strip()
    candidates = []
    if configured:
        candidates.append(pathlib.Path(configured).expanduser())
    candidates.extend(
        [
            pathlib.Path.home() / ".ssh" / "id_ed25519.pub",
            pathlib.Path.home() / ".ssh" / "id_rsa.pub",
        ]
    )
    for path in candidates:
        if path.exists():
            key = path.read_text(encoding="utf-8").strip()
            if key:
                return key
    raise FileNotFoundError(
        "No SSH public key found. Generate one with `ssh-keygen -t ed25519` or set `ssh_public_key_path` in config.json."
    )


def resolve_oci_targets(
    oci_cfg: dict[str, Any],
    app_cfg: dict[str, Any],
    compute_client: oci.core.ComputeClient,
    network_client: oci.core.VirtualNetworkClient,
    identity_client: oci.identity.IdentityClient,
) -> tuple[str, str, str, str]:
    compartment_id = str(app_cfg.get("compartment_id", "")).strip() or oci_cfg["tenancy"]

    ad = str(app_cfg.get("availability_domain", "")).strip()
    if not ad:
        ads = identity_client.list_availability_domains(compartment_id).data
        if not ads:
            raise RuntimeError("Could not auto-discover Availability Domain.")
        ad = ads[0].name

    subnet_id = str(app_cfg.get("subnet_id", "")).strip()
    if not subnet_id:
        subnets = network_client.list_subnets(compartment_id).data
        public_subnets = [s for s in subnets if not s.prohibit_public_ip_on_vnic]
        if not public_subnets:
            raise RuntimeError(
                "No public subnet found in compartment. Create a VCN with a public subnet in OCI Console or set `subnet_id` in config.json."
            )
        subnet_id = public_subnets[0].id

    image_id = str(app_cfg.get("image_id", "")).strip()
    if not image_id:
        images = compute_client.list_images(
            compartment_id=compartment_id,
            operating_system="Canonical Ubuntu",
            operating_system_version="24.04",
            shape=SHAPE,
            sort_by="TIMECREATED",
            sort_order="DESC",
            limit=5,
        ).data
        if not images:
            raise RuntimeError(
                "Could not auto-discover Ubuntu 24.04 ARM image. Set `image_id` explicitly in config.json."
            )
        image_id = images[0].id

    return compartment_id, ad, subnet_id, image_id


def wait_for_running(
    compute_client: oci.core.ComputeClient,
    instance_id: str,
    log_fn,
    timeout_s: int = 300,
) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            inst = compute_client.get_instance(instance_id).data
            if inst.lifecycle_state == "RUNNING":
                return True
            if inst.lifecycle_state in ("TERMINATING", "TERMINATED"):
                return False
        except Exception as exc:
            log_fn(f"Waiting for RUNNING (transient error): {exc}")
        time.sleep(6)
    return False


def get_public_ip(
    compute_client: oci.core.ComputeClient,
    network_client: oci.core.VirtualNetworkClient,
    compartment_id: str,
    instance_id: str,
) -> str | None:
    for _ in range(25):
        try:
            attachments = compute_client.list_vnic_attachments(
                compartment_id=compartment_id, instance_id=instance_id
            ).data
            for att in attachments:
                if att.vnic_id:
                    vnic = network_client.get_vnic(att.vnic_id).data
                    if vnic.public_ip:
                        return vnic.public_ip
        except Exception:
            pass
        time.sleep(5)
    return None


def upgrade_instance_to_target(
    compute_client: oci.core.ComputeClient,
    blockstorage_client: oci.core.BlockstorageClient,
    compartment_id: str,
    availability_domain: str,
    instance_id: str,
    current_ocpus: float,
    current_mem_gb: float,
    current_boot_gb: int,
    target_ocpus: float,
    target_mem_gb: float,
    target_boot_gb: int,
    log_fn,
) -> tuple[bool, bool, str]:
    boot_ok = current_boot_gb >= target_boot_gb
    shape_ok = current_ocpus >= target_ocpus and current_mem_gb >= target_mem_gb
    notes: list[str] = []

    if not boot_ok:
        log_fn(f"Upgrading boot volume {current_boot_gb}GB -> {target_boot_gb}GB...")
        for attempt in range(1, 7):
            try:
                bvas = compute_client.list_boot_volume_attachments(
                    availability_domain=availability_domain,
                    compartment_id=compartment_id,
                    instance_id=instance_id,
                ).data
                if not bvas:
                    raise RuntimeError("Boot volume attachment not found yet")
                bv_id = bvas[0].boot_volume_id
                blockstorage_client.update_boot_volume(
                    bv_id,
                    oci.core.models.UpdateBootVolumeDetails(size_in_gbs=target_boot_gb),
                )
                boot_ok = True
                notes.append(f"Boot volume upgraded to {target_boot_gb}GB")
                log_fn(f"Boot volume upgraded to {target_boot_gb}GB (id={bv_id}).")
                break
            except oci.exceptions.ServiceError as err:
                log_fn(
                    f"Boot volume upgrade attempt {attempt}/6 failed (HTTP {err.status}): {err.message}"
                )
                if attempt < 6:
                    time.sleep(25)
                else:
                    notes.append(f"Boot volume upgrade pending (HTTP {err.status}: {err.message})")
            except Exception as exc:
                log_fn(f"Boot volume upgrade attempt {attempt}/6 error: {exc}")
                if attempt < 6:
                    time.sleep(25)
                else:
                    notes.append(f"Boot volume upgrade error: {exc}")

    if not shape_ok:
        log_fn(
            f"Upgrading shape {int(current_ocpus)}C/{int(current_mem_gb)}G -> "
            f"{int(target_ocpus)}C/{int(target_mem_gb)}G..."
        )
        for attempt in range(1, 6):
            try:
                compute_client.update_instance(
                    instance_id,
                    oci.core.models.UpdateInstanceDetails(
                        shape_config=oci.core.models.UpdateInstanceShapeConfigDetails(
                            ocpus=target_ocpus,
                            memory_in_gbs=target_mem_gb,
                        )
                    ),
                )
                shape_ok = True
                notes.append(
                    f"Shape upgraded to {int(target_ocpus)} OCPU / {int(target_mem_gb)} GB RAM"
                )
                log_fn(
                    f"Shape upgrade accepted: {int(target_ocpus)} OCPU / {int(target_mem_gb)} GB RAM."
                )
                break
            except oci.exceptions.ServiceError as err:
                log_fn(
                    f"Shape upgrade attempt {attempt}/5 failed (HTTP {err.status}): {err.message}"
                )
                if attempt < 5:
                    time.sleep(30)
                else:
                    notes.append(f"Shape upgrade pending (HTTP {err.status}: {err.message})")
            except Exception as exc:
                log_fn(f"Shape upgrade attempt {attempt}/5 error: {exc}")
                if attempt < 5:
                    time.sleep(30)
                else:
                    notes.append(f"Shape upgrade error: {exc}")

    return boot_ok, shape_ok, "; ".join(notes) if notes else "Already at target specs"


def sleep_interruptible(seconds: int) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        if not running or winner_exists():
            return False
        time.sleep(min(2, max(0.1, end - time.time())))
    return not winner_exists()


def run_worker(
    worker_name: str,
    ocpus: float,
    memory_gb: float,
    boot_gb: int,
    initial_delay_s: int,
    worker_log_name: str,
) -> None:
    app_cfg = load_app_config()
    oci_config_file = str(
        pathlib.Path(app_cfg.get("oci_config_file", "~/.oci/config")).expanduser()
    )
    oci_profile = str(app_cfg.get("oci_profile", "DEFAULT")).strip() or "DEFAULT"
    display_name = str(app_cfg.get("display_name", "a1-free-200gb")).strip() or "a1-free-200gb"

    target_ocpus = float(app_cfg.get("target_ocpus", 4))
    target_mem_gb = float(app_cfg.get("target_memory_gb", 24))
    target_boot_gb = int(app_cfg.get("target_boot_volume_gb", 200))

    base_wait = int(app_cfg.get("base_wait_seconds", 65))
    jitter_max = int(app_cfg.get("jitter_max_seconds", 8))
    rl_base = int(app_cfg.get("rate_limit_base_wait_seconds", 90))
    rl_max = int(app_cfg.get("rate_limit_max_wait_seconds", 300))

    tg_token = str(app_cfg.get("telegram_bot_token", "")).strip()
    tg_chat_id = str(app_cfg.get("telegram_chat_id", "")).strip()

    worker_log_file = SCRIPT_DIR / worker_log_name

    def log(msg: str) -> None:
        line = f"{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} - [{oci_profile}:{worker_name}] {msg}"
        print(line, flush=True)
        for lf in (worker_log_file, COMBINED_LOG_FILE):
            with lf.open("a", encoding="utf-8") as f:
                f.write(line + "\n")

    if winner_exists():
        log("Winner lock already exists before start. Delete winner.lock to start a new run.")
        sys.exit(0)

    oci_cfg = oci.config.from_file(file_location=oci_config_file, profile_name=oci_profile)
    oci.config.validate_config(oci_cfg)

    compute_client = oci.core.ComputeClient(
        oci_cfg, retry_strategy=oci.retry.NoneRetryStrategy()
    )
    network_client = oci.core.VirtualNetworkClient(
        oci_cfg, retry_strategy=oci.retry.NoneRetryStrategy()
    )
    blockstorage_client = oci.core.BlockstorageClient(
        oci_cfg, retry_strategy=oci.retry.NoneRetryStrategy()
    )
    identity_client = oci.identity.IdentityClient(
        oci_cfg, retry_strategy=oci.retry.NoneRetryStrategy()
    )

    ssh_pub_key = resolve_ssh_public_key(app_cfg)
    compartment_id, ad, subnet_id, image_id = resolve_oci_targets(
        oci_cfg, app_cfg, compute_client, network_client, identity_client
    )

    launch_details = oci.core.models.LaunchInstanceDetails(
        availability_domain=ad,
        compartment_id=compartment_id,
        display_name=display_name,
        shape=SHAPE,
        shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
            ocpus=ocpus,
            memory_in_gbs=memory_gb,
        ),
        source_details=oci.core.models.InstanceSourceViaImageDetails(
            image_id=image_id,
            boot_volume_size_in_gbs=boot_gb,
        ),
        create_vnic_details=oci.core.models.CreateVnicDetails(
            subnet_id=subnet_id,
            assign_public_ip=True,
        ),
        metadata={"ssh_authorized_keys": ssh_pub_key},
    )

    log(
        f"Started worker ({int(ocpus)} OCPU / {int(memory_gb)}GB / {boot_gb}GB) | "
        f"region={oci_cfg.get('region')} | AD={ad} | initial_delay={initial_delay_s}s"
    )
    if initial_delay_s > 0 and not sleep_interruptible(initial_delay_s):
        log("Another worker won during initial delay. Stopping.")
        sys.exit(0)

    attempt = 0
    rate_limit_streak = 0
    last_429_alert = 0.0

    while running:
        if winner_exists():
            log("Another worker already created an A1.Flex instance. Stopping cleanly.")
            sys.exit(0)

        attempt += 1
        try:
            resp = compute_client.launch_instance(launch_details)
            instance = resp.data
            won = claim_winner(worker_name, instance.id)
            log(
                f"Attempt #{attempt} - SUCCESS! Instance created: id={instance.id}, "
                f"state={instance.lifecycle_state}, primary_winner={won}"
            )

            is_running = wait_for_running(compute_client, instance.id, log)
            public_ip = get_public_ip(compute_client, network_client, compartment_id, instance.id)
            log(f"Instance running={is_running}, Public IP={public_ip}")

            boot_ok, shape_ok, upgrade_note = upgrade_instance_to_target(
                compute_client,
                blockstorage_client,
                compartment_id,
                ad,
                instance.id,
                ocpus,
                memory_gb,
                boot_gb,
                target_ocpus,
                target_mem_gb,
                target_boot_gb,
                log,
            )

            ip_line = f"🌐 Public IP: <code>{public_ip}</code>\n" if public_ip else ""
            send_telegram(
                tg_token,
                tg_chat_id,
                f"🎉 <b>[{oci_profile}] A1.Flex Created by {worker_name}!</b> 🎉\n\n"
                f"📦 Initial: {int(ocpus)} OCPU / {int(memory_gb)} GB / {boot_gb} GB\n"
                f"⬆️ Upgrade to {int(target_ocpus)}C/{int(target_mem_gb)}G/{target_boot_gb}G: "
                f"boot_ok={boot_ok}, shape_ok={shape_ok}\n"
                f"📝 {upgrade_note}\n"
                f"{ip_line}"
                f"🆔 Instance ID: <code>{instance.id}</code>\n"
                f"🔢 Attempt: #{attempt}",
            )
            sys.exit(0)

        except oci.exceptions.ServiceError as err:
            msg = err.message or str(err)
            code = err.code or ""
            status = err.status

            if "Out of host capacity" in msg or (status == 500 and "capacity" in msg.lower()):
                rate_limit_streak = 0
                wait_s = base_wait + random.randint(0, jitter_max)
                log(f"Attempt #{attempt} - Out of host capacity (500). Waiting {wait_s}s...")
                if not sleep_interruptible(wait_s):
                    log("Another worker won while waiting. Stopping cleanly.")
                    sys.exit(0)
                continue

            if status == 429 or code == "TooManyRequests":
                rate_limit_streak += 1
                wait_s = min(rl_base * (2 ** (rate_limit_streak - 1)), rl_max) + random.randint(
                    0, 12
                )
                log(
                    f"Attempt #{attempt} - 429 TooManyRequests (streak {rate_limit_streak}). "
                    f"Backing off {wait_s}s..."
                )
                now = time.time()
                if now - last_429_alert >= TELEGRAM_429_COOLDOWN:
                    last_429_alert = now
                    send_telegram(
                        tg_token,
                        tg_chat_id,
                        f"⚠️ <b>[{oci_profile}:{worker_name}] 429 Rate Limited</b>\nBacking off {wait_s}s.",
                    )
                if not sleep_interruptible(wait_s):
                    log("Another worker won while backing off. Stopping cleanly.")
                    sys.exit(0)
                continue

            if status in (500, 502, 503, 504):
                wait_s = base_wait + random.randint(0, jitter_max)
                log(
                    f"Attempt #{attempt} - Transient HTTP {status} ({code}): {msg}. Waiting {wait_s}s..."
                )
                if not sleep_interruptible(wait_s):
                    sys.exit(0)
                continue

            log(f"Attempt #{attempt} - FATAL HTTP {status} ({code}): {msg}")
            send_telegram(
                tg_token,
                tg_chat_id,
                f"❌ <b>[{oci_profile}:{worker_name}] Stopped (HTTP {status})</b>\n"
                f"Code: <code>{code}</code>\nMessage: {msg[:250]}",
            )
            sys.exit(1)

        except Exception as exc:
            wait_s = base_wait + random.randint(0, jitter_max)
            log(f"Attempt #{attempt} - Network/unexpected error: {exc}. Waiting {wait_s}s...")
            if not sleep_interruptible(wait_s):
                sys.exit(0)
