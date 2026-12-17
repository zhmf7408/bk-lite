/** 工具结果是否应展示为失败。结构化结果只看信封，不扫返回正文。 */

const PLAIN_TEXT_FAILURE =
  /无法加载\s*kubernetes|请检查 kubeconfig|unauthorized|\b401\b|\b403\b|invalid[_\s-]?credentials|permission denied|AttributeError|TypeError|decrypt failed|解密失败/i;

const parseResultObject = (text: string): Record<string, unknown> | null => {
  if (!text.startsWith('{')) return null;
  try {
    const value = JSON.parse(text) as unknown;
    if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
    return value as Record<string, unknown>;
  } catch {
    return null;
  }
};

const hasTopLevelError = (payload: Record<string, unknown>): boolean => {
  const error = payload.error;
  if (typeof error === 'string') return error.trim().length > 0;
  return error !== undefined && error !== null;
};

export const isToolResultErrorContent = (content: string): boolean => {
  const text = String(content || '').trim();
  if (!text) return false;

  const payload = parseResultObject(text);
  if (payload) {
    if (payload.success === true) return false;
    if (payload.success === false) return true;
    return hasTopLevelError(payload);
  }

  if (/^Python 执行失败（退出码 -?\d+）[：:]/.test(text)) return true;
  if (PLAIN_TEXT_FAILURE.test(text)) return true;
  if (/^error[:\s]/i.test(text) || /^exception[:\s]/i.test(text)) return true;
  return false;
};
