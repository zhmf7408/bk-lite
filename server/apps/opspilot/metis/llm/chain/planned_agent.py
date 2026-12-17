"""分步执行图已删除。技能对话走 Codex。"""


def result_token_limit_for_request(request):
    # 原生以 4 字符/token 估算；用现有单消息额度约束其字符上限，
    # 避免中文结果在下一层小窗口裁剪时再次丢失。不是新的动态预算策略。
    trim = getattr(request, "message_trim_config", None)
    single = trim.get("max_single_message_tokens", 4000) if isinstance(trim, dict) else getattr(trim, "max_single_message_tokens", 4000)
    return min(20000, max(1, int(single or 4000) // 4))


def create_planned_agent(*, model, tools, backend, system_prompt=None, middleware=(), skills=None, interrupt_on=None, result_token_limit=1000):
    raise RuntimeError("分步执行图已删除，技能对话走 Codex。")
