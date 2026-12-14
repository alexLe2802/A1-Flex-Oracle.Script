from oci_a1_worker import run_worker

if __name__ == "__main__":
    run_worker(
        worker_name="3c6g50g",
        ocpus=3.0,
        memory_gb=6.0,
        boot_gb=50,
        initial_delay_s=44,
        worker_log_name="worker_3c6g50g.log",
    )
