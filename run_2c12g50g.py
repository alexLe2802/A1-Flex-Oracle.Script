from oci_a1_worker import run_worker

if __name__ == "__main__":
    run_worker(
        worker_name="2c12g50g",
        ocpus=2.0,
        memory_gb=12.0,
        boot_gb=50,
        initial_delay_s=22,
        worker_log_name="worker_2c12g50g.log",
    )
