/**
 * companion/attribution ——形象作者 / 许可 / 来源的只读归一化面。
 *
 * 我是：把后端 descriptor（avatar.json 的可选键，或服务端从目录内
 * LICENSE / SOURCE 解析出的信息）归一成界面可直接展示的三行文本；
 * 我不是：许可校验、下载或写入（只读展示）。
 *
 * 兼容面（缺什么就空什么，不猜测、不拼造）：
 * - `attribution` 对象：author / creator / artist / license / license_url /
 *   source_url / url / source；
 * - 顶层平铺键：author / creator / artist / license / license_name /
 *   license_url / licenseUrl / source_url / sourceUrl / homepage；
 * - `source` 对象（含既有 VTS 来源块）：author / creator / license /
 *   license_url / url / source_url / homepage；
 * - 任一处为字符串时只作文本，不当作可点击链接，除非通过 http(s) 校验。
 */
export interface AvatarAttribution {
  author: string;
  license: string;
  licenseUrl: string;
  sourceUrl: string;
  sourceLabel: string;
}

export const EMPTY_AVATAR_ATTRIBUTION: AvatarAttribution = {
  author: '',
  license: '',
  licenseUrl: '',
  sourceUrl: '',
  sourceLabel: '',
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function text(value: unknown): string {
  return typeof value === 'string' ? value.trim() : '';
}

function firstText(...values: unknown[]): string {
  for (const value of values) {
    const result = text(value);
    if (result) return result;
  }
  return '';
}

/** 只放行 http(s) 绝对地址（拒绝 javascript: / data: 等）。 */
export function isSafeExternalUrl(value: string): boolean {
  const candidate = text(value);
  if (!candidate) return false;
  try {
    const url = new URL(candidate);
    return url.protocol === 'http:' || url.protocol === 'https:';
  } catch {
    return false;
  }
}

function safeUrl(value: unknown): string {
  const candidate = text(value);
  return isSafeExternalUrl(candidate) ? candidate : '';
}

/**
 * descriptor → 展示用作者/许可/来源。
 * `source` 既可能是 VTS 来源对象，也可能是 avatar.json 里的字符串说明；
 * 字符串形态写入 sourceLabel（没有来源链接时作为一行来源文本展示）。
 */
export function readAvatarAttribution(input: unknown): AvatarAttribution {
  if (!isRecord(input)) return { ...EMPTY_AVATAR_ATTRIBUTION };
  const attribution = isRecord(input.attribution) ? input.attribution : {};
  const source = isRecord(input.source) ? input.source : {};
  const metadata = isRecord(input.metadata) ? input.metadata : {};
  const rawSource = input.source;
  const rawAttribution = input.attribution;

  const sourceLabel = firstText(
    attribution.source_label,
    attribution.sourceLabel,
    source.title,
    source.name,
    typeof rawSource === 'string' ? rawSource : '',
    typeof rawAttribution === 'string' ? rawAttribution : '',
  );

  return {
    author: firstText(
      attribution.author,
      attribution.creator,
      attribution.artist,
      input.author,
      input.creator,
      input.artist,
      source.author,
      source.creator,
      metadata.author,
    ),
    license: firstText(
      attribution.license,
      attribution.license_name,
      attribution.licenseName,
      input.license,
      input.license_name,
      source.license,
      metadata.license,
    ),
    licenseUrl: safeUrl(
      firstText(
        attribution.license_url,
        attribution.licenseUrl,
        input.license_url,
        input.licenseUrl,
        source.license_url,
        source.licenseUrl,
        metadata.license_url,
      ),
    ),
    sourceUrl: safeUrl(
      firstText(
        attribution.source_url,
        attribution.sourceUrl,
        attribution.url,
        input.source_url,
        input.sourceUrl,
        input.homepage,
        source.source_url,
        source.sourceUrl,
        source.url,
        source.homepage,
        metadata.source_url,
      ),
    ),
    sourceLabel,
  };
}

/** 是否有任何可展示的作者/许可/来源信息。 */
export function hasAvatarAttribution(value: AvatarAttribution): boolean {
  return Boolean(
    value.author || value.license || value.licenseUrl || value.sourceUrl || value.sourceLabel,
  );
}
