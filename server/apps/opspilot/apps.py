import sys
from pathlib import Path

from django.apps import AppConfig

from apps.core.logger import opspilot_logger as logger

# 这些命令属于启动门禁或测试进程。临时目录清扫是运行期的事，不放进 batch_init。
_SKIP_CODEX_HOME_SWEEP = frozenset({"batch_init", "migrate", "makemigrations", "collectstatic", "pytest", "pytest.exe"})


def serving_process_sweeps_codex_homes(argv: list[str] | None = None) -> bool:
    names = {Path(part).name.lower() for part in (argv if argv is not None else sys.argv)}
    return not bool(names & _SKIP_CODEX_HOME_SWEEP)


class OpspilotConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.opspilot"
    verbose_name = "opspilot management"

    def ready(self):
        from apps.opspilot.services.wiki.wiki_budget_service import load_wiki_budget_config

        load_wiki_budget_config(force_reload=True)
        import apps.opspilot.nats_api  # noqa

        # ready 里导入。模块顶层会在应用就绪前拉起模型，注册装饰器也只能执行一次。
        import apps.opspilot.nats_credential_refs  # noqa: F401
        import apps.opspilot.signals  # noqa: F401  # 注册信号处理器
        from apps.opspilot.memory.engines.local_engine import LocalMemoryEngine
        from apps.opspilot.memory.engines.registry import MemoryEngineRegistry

        MemoryEngineRegistry.register("local", LocalMemoryEngine)
        if not serving_process_sweeps_codex_homes():
            return
        try:
            # 这个模块会带上规划器和 LangChain。启动门禁已经在上面返回，这里只给运行期进程。
            from apps.opspilot.metis.llm.agent.codex_skill import sweep_codex_homes_on_process_start

            sweep_codex_homes_on_process_start()
        except Exception as exc:
            logger.warning(
                "event=codex_home_sweep_failed failed_stage=startup error_type=%s",
                type(exc).__name__,
            )
