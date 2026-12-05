from netbox.jobs import JobRunner, system_job
from netbox.plugins import get_plugin_config
from netbox.registry import registry

from .choices import ImportStatusChoices
from .models import ImportJob
from .services.import_service import build_importer, run_import

__all__ = ("ImportHistoryJobRunner", "InventoryObservationJob", "observation_interval", "register_observation_job")


class ImportHistoryJobRunner(JobRunner):
    """Runs a queued file import for a pending ImportJob on NetBox's RQ workers."""

    class Meta:
        name = "IP history import"

    def run(self, data: bytes, format: str = "csv", delimiter: str = ",", **kwargs):
        import_job = ImportJob.objects.select_related("source").get(pk=self.job.object_id)
        if import_job.status != ImportStatusChoices.PENDING:
            self.logger.warning("Import job %s is %s, not pending; skipping", import_job.pk, import_job.status)
            return
        try:
            importer = build_importer(import_job.source, data, format=format, delimiter=delimiter)
        except Exception as exc:
            # run_import() never started: record the failure on the import job, not only on the NetBox job.
            import_job.status = ImportStatusChoices.FAILED
            import_job.error_details = [{"row": None, "error": str(exc)}]
            import_job.save(update_fields=["status", "error_details"])
            raise
        result, _ = run_import(import_job.source, importer, job=import_job, data=data, user=import_job.user)
        for warning in result.warnings:
            self.logger.warning(warning)
        self.logger.info(
            "Imported %s of %s records (%s duplicates, %s errors)",
            result.created,
            result.total,
            result.duplicates,
            result.error_count,
        )
        self.job.data = result.as_summary()


def observation_interval() -> int:
    """
    The ``observation_interval`` plugin setting in minutes; 0 (disabled) when absent, zero, negative or invalid.
    """
    value = get_plugin_config("netbox_ip_history", "observation_interval", 0)
    if isinstance(value, bool):
        return 0
    try:
        value = int(value)
    except (TypeError, ValueError):
        return 0
    return max(value, 0)


class InventoryObservationJob(JobRunner):
    """
    Periodic inventory observation (OP-09 snapshot, OP-10 reconciliation): services.observe.observe_inventory().

    Does nothing unless ``PLUGINS_CONFIG["netbox_ip_history"]["observation_interval"]`` (minutes) is set. A run
    that finds it disabled clears its own interval, so a schedule left from an earlier configuration stops.
    """

    class Meta:
        name = "IP history inventory observation"

    def run(self, *args, **kwargs):
        if not observation_interval():
            self.logger.info("Inventory observation is disabled (observation_interval is not set); nothing done")
            self.job.interval = None  # handle() reschedules only jobs that still have an interval
            self.job.data = {"disabled": True}
            return
        from .services.observe import observe_inventory

        counts = observe_inventory()
        self.logger.info(
            "Observed %s address(es): %s observation(s) recorded, %s unchanged, %s asset(s) seeded",
            counts["observed"], counts["created"], counts["unchanged"], counts["assets_seeded"],
        )
        self.job.data = counts


def register_observation_job() -> bool:
    """
    Register InventoryObservationJob as a NetBox system job when ``observation_interval`` is set.

    NetBox's rqworker schedules every registered system job at start (``enqueue_once``), so call this from
    the plugin's ``ready()``. Returns whether the job is registered; a disabled setting registers nothing.
    """
    interval = observation_interval()
    if not interval:
        registry["system_jobs"].pop(InventoryObservationJob, None)
        return False
    system_job(interval=interval)(InventoryObservationJob)
    return True
