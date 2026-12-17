export const MODEL_TYPE_OPTIONS: Record<string, string> = {
  'deep-seek': 'DeepSeek',
  'chat-gpt': 'ChatGPT',
  'hugging_face': 'HuggingFace',
};

import type {ProtocolType, ProviderResourceType, VendorType} from '@/app/opspilot/types/provider';

export const MODEL_CATEGORY_OPTIONS = [
  { value: 'text', label: '文本类', labelKey: 'provider.categoryText' },
  { value: 'multimodal', label: '多模态', labelKey: 'provider.categoryMultimodal' },
  { value: 'reasoning', label: '推理增强', labelKey: 'provider.categoryReasoning' },
  { value: 'code', label: '代码类', labelKey: 'provider.categoryCode' },
  { value: 'other', label: '其他', labelKey: 'common.other' }
];

export const modelCategoryLabel = (
  value: string,
  t: (key: string, defaultMessage?: string) => string,
): string => {
  const option = MODEL_CATEGORY_OPTIONS.find((item) => item.value === value);
  return option ? t(option.labelKey, option.label) : value;
};

export const MODEL_CATEGORY_MAPPING: Record<string, string> = MODEL_CATEGORY_OPTIONS.reduce(
  (acc, option) => {
    acc[option.value] = option.label;
    return acc;
  },
  {} as Record<string, string>
);

export const CONFIG_MAP: Record<string, string> = {
  llm_model: 'llm_config',
  embed_provider: 'embed_config',
  rerank_provider: 'rerank_config',
  ocr_provider: 'ocr_config',
};

export const PROVIDER_TYPE_MAP: Record<string, string> = {
  llm_model: 'llm',
  embed_provider: 'embed',
  rerank_provider: 'rerank',
  ocr_provider: 'ocr',
};

export const MODEL_TABS: Array<{ key: string; label: string; type: ProviderResourceType }> = [
  { key: '1', label: 'LLM Model', type: 'llm_model' },
  { key: '2', label: 'Embed Model', type: 'embed_provider' },
  { key: '3', label: 'Rerank Model', type: 'rerank_provider' },
  { key: '4', label: 'OCR Model', type: 'ocr_provider' },
];

export const VENDOR_OPTIONS: Array<{
  value: VendorType;
  label: string;
  /** 非空表示 label 是中文兜底值，渲染处应走 t(labelKey, label) */
  labelKey?: string;
  icon: string;
  defaultApiBase: string;
}> = [
  { value: 'openai', label: 'OpenAI', icon: 'GPT', defaultApiBase: 'https://api.openai.com/v1' },
  { value: 'azure', label: 'Azure', icon: 'azure', defaultApiBase: 'https://{resource}.openai.azure.com/' },
  { value: 'aliyun', label: '阿里云', labelKey: 'provider.vendorAliyun', icon: 'Alibaba', defaultApiBase: 'https://dashscope.aliyuncs.com/compatible-mode/v1' },
  { value: 'zhipu', label: '智谱', labelKey: 'provider.vendorZhipu', icon: 'Zhipu', defaultApiBase: 'https://open.bigmodel.cn/api/paas/v4' },
  { value: 'baidu', label: '百度', labelKey: 'provider.vendorBaidu', icon: 'Baidu', defaultApiBase: 'https://qianfan.baidubce.com/v2' },
  { value: 'deepseek', label: 'DeepSeek', icon: 'DeepSeek', defaultApiBase: 'https://api.deepseek.com/v1' },
  { value: 'other', label: '其他', labelKey: 'common.other', icon: 'Default', defaultApiBase: '' },
];

const vendorFieldMap = (
  field: 'label' | 'icon',
  retiredAnthropic: string,
): Record<VendorType, string> => {
  const record = {} as Record<VendorType, string>;
  for (const option of VENDOR_OPTIONS) {
    record[option.value] = option[field];
  }
  record.anthropic = retiredAnthropic;
  return record;
};

export const VENDOR_LABEL_MAP: Record<VendorType, string> = vendorFieldMap('label', 'Anthropic');

/** 取供应商展示名：优先走 locale，缺词条时回退中文 label。 */
export const vendorDisplayName = (
  vendorType: VendorType,
  t: (key: string, defaultMessage?: string) => string
): string => {
  const option = VENDOR_OPTIONS.find((item) => item.value === vendorType);
  if (!option) return vendorType === 'anthropic' ? 'Anthropic' : '--';
  return option.labelKey ? t(option.labelKey, option.label) : option.label;
};

export const VENDOR_ICON_MAP: Record<VendorType, string> = vendorFieldMap('icon', 'Anthropic');

export const getVendorOption = (vendorType: VendorType) => {
  return VENDOR_OPTIONS.find((option) => option.value === vendorType);
};

export const getConfigField = (type: string): string | undefined => {
  return CONFIG_MAP[type];
};

export const getProviderType = (type: ProviderResourceType): string | undefined => {
  return PROVIDER_TYPE_MAP[type];
};

// 协议类型选项
export const PROTOCOL_TYPE_OPTIONS: Array<{
  value: ProtocolType;
  label: string;
  labelKey: string;
  defaultApiBase: string;
}> = [
  { value: 'openai', label: 'OpenAI 协议', labelKey: 'provider.protocolOpenai', defaultApiBase: '' },
];

// 获取供应商类型对应的默认协议
export const getDefaultProtocolType = (_vendorType: VendorType): ProtocolType => {
  return 'openai';
};

// 协议只保留 OpenAI，供应商表单不再提供协议选择。
export const supportsProtocolSelection = (_vendorType: VendorType): boolean => {
  return false;
};

/** 支持从供应商 /models 同步的类型（与后端 SYNC_SUPPORTED_VENDOR_TYPES 对齐；anthropic 除外） */
export const SYNC_SUPPORTED_VENDOR_TYPES: VendorType[] = [
  'openai',
  'azure',
  'aliyun',
  'zhipu',
  'baidu',
  'deepseek',
  'other',
];

export const isVendorSyncSupported = (vendorType?: VendorType | string | null): boolean => {
  if (!vendorType || vendorType === 'anthropic') {
    return false;
  }
  return SYNC_SUPPORTED_VENDOR_TYPES.includes(vendorType as VendorType);
};
