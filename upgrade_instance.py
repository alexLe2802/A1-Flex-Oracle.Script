import argparse
import datetime
import pathlib
import random
import signal
import sys
import time

import oci
from oci_a1_worker import COMBINED_LOG_FILE, load_app_config, send_telegram

running = True


def _stop(signum, frame):
    global running
    running = False
    sys.exit(0)


signal.signal(signal.SIGINT, _stop)
signal.signal(signal.SIGTERM, _stop)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Retry upgrading an existing A1.Flex instance to target OCPU/RAM/Boot Volume."
    )
    parser.add_argument("--instance-id", required=True, help="Target OCI Instance OCID")
    args = parser.parse_args()

    app_cfg = load_app_config()
    oci_config_file = str(
        pathlib.Path(app_cfg.get("oci_config_file", "~/.oci/config")).expanduser()
    )
    oci_profile = str(app_cfg.get("oci_profile", "DEFAULT")).strip() or "DEFAULT"
    target_ocpus = float(app_cfg.get("target_ocpus", 4))
    target_mem_gb = float(app_cfg.get("target_memory_gb", 24))
    target_boot_gb = int(app_cfg.get("target_boot_volume_gb", 200))
    base_wait = int(app_cfg.get("base_wait_seconds", 60))
    jitter_max = int(app_cfg.get("jitter_max_seconds", 6))
    tg_token = str(app_cfg.get("telegram_bot_token", "")).strip()
    tg_chat_id = str(app_cfg.get("telegram_chat_id", "")).strip()

    def log(msg: str) -> None:
        line = f"{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} - [{oci_profile}:upgrade] {msg}"
        print(line, flush=True)
        with COMBINED_LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(line + "\n")

    oci_cfg = oci.config.from_file(file_location=oci_config_file, profile_name=oci_profile)
    oci.config.validate_config(oci_cfg)

    compute_client = oci.core.ComputeClient(
        oci_cfg, retry_strategy=oci.retry.NoneRetryStrategy()
    )
    blockstorage_client = oci.core.BlockstorageClient(
        oci_cfg, retry_strategy=oci.retry.NoneRetryStrategy()
    )

    attempt = 0
    streak_429 = 0
    log(
        f"Started upgrade loop for {args.instance_id} -> "
        f"{int(target_ocpus)} OCPU / {int(target_mem_gb)} GB RAM / {target_boot_gb} GB"
    )

    while running:
        attempt += 1
        try:
            inst = compute_client.get_instance(args.instance_id).data

            # 1. Ensure boot volume is at target size
            bvas = compute_client.list_boot_volume_attachments(
                availability_domain=inst.availability_domain,
                compartment_id=inst.compartment_id,
                instance_id=args.instance_id,
            ).data
            if bvas:
                bv = blockstorage_client.get_boot_volume(bvas[0].boot_volume_id).data
                if bv.size_in_gbs < target_boot_gb and bv.lifecycle_state == "AVAILABLE":
                    blockstorage_client.update_boot_volume(
                        bv.id,
                        oci.core.models.UpdateBootVolumeDetails(size_in_gbs=target_boot_gb),
                    )
                    log(f"Boot volume upgraded to {target_boot_gb} GB.")

            # 2. Ensure OCPU & RAM are at target
            if (
                inst.shape_config.ocpus >= target_ocpus
                and inst.shape_config.memory_in_gbs >= target_mem_gb
            ):
                log(
                    f"Instance already at {inst.shape_config.ocpus} OCPU / "
                    f"{inst.shape_config.memory_in_gbs} GB. Done!"
                )
                sys.exit(0)

            res = compute_client.update_instance(
                args.instance_id,
                oci.core.models.UpdateInstanceDetails(
                    shape_config=oci.core.models.UpdateInstanceShapeConfigDetails(
                        ocpus=target_ocpus,
                        memory_in_gbs=target_mem_gb,
                    )
                ),
            ).data
            log(
                f"Attempt #{attempt} - UPGRADE SUCCESS! {res.shape_config.ocpus} OCPU / "
                f"{res.shape_config.memory_in_gbs} GB (state={res.lifecycle_state})"
            )
            send_telegram(
                tg_token,
                tg_chat_id,
                f"🚀 <b>[{oci_profile}] A1.Flex Upgraded!</b>\n"
                f"Specs: {int(target_ocpus)} OCPU / {int(target_mem_gb)} GB RAM / {target_boot_gb} GB\n"
                f"Instance: <code>{args.instance_id}</code>",
            )
            sys.exit(0)

        except oci.exceptions.ServiceError as err:
            if err.status == 429 or err.code == "TooManyRequests":
                streak_429 += 1
                wait_s = min(90 * (2 ** (streak_429 - 1)), 300) + random.randint(0, 10)
                log(f"Attempt #{attempt} - 429 TooManyRequests. Backing off {wait_s}s...")
                time.sleep(wait_s)
                continue

            streak_429 = 0
            wait_s = base_wait + random.randint(0, jitter_max)
            log(f"Attempt #{attempt} - HTTP {err.status} ({err.code}): {err.message}. Waiting {wait_s}s...")
            time.sleep(wait_s)

        except Exception as exc:
            wait_s = base_wait + random.randint(0, jitter_max)
            log(f"Attempt #{attempt} - Error: {exc}. Waiting {wait_s}s...")
            time.sleep(wait_s)


if __name__ == "__main__":
    main()
