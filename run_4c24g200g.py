from oci_a1_worker import load_app_config, run_worker

if __name__ == "__main__":
    cfg = load_app_config()
    run_worker(
        worker_name="4c24g200g",
        ocpus=float(cfg.get("target_ocpus", 4)),
        memory_gb=float(cfg.get("target_memory_gb", 24)),
        boot_gb=int(cfg.get("target_boot_volume_gb", 200)),
        initial_delay_s=0,
        worker_log_name="worker_4c24g200g.log",
    )
