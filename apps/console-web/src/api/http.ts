/**
 * @fileoverview 平台 HTTP 请求客户端、统一信封解包与二进制报告下载封装
 * HTTP Client, API Envelope Unwrapper & Report Blob Downloader for AQA Console Web.
 *
 * 所有 JSON 接口遵循 `{ success, data, error }` 标准信封协议；
 * 报告导出接口通过 Blob 下载封装自动解析 `Content-Disposition` 文件名并触发浏览器下载。
 */

import axios, { type AxiosRequestConfig } from 'axios';
import type { ApiEnvelope } from '@/types/domain';

/**
 * 共享 Axios 实例：开发环境经由 Vite Proxy 转发 `/api/*` 至 `platform-api:4800`。
 * Shared Axios instance configured with 60s timeout for heavy analysis / execution endpoints.
 */
export const httpClient = axios.create({
  baseURL: '',
  timeout: 60000,
  headers: {
    'Content-Type': 'application/json',
  },
});

/**
 * 发送请求并自动解包平台 `{ success, data, error }` 信封。
 * Executes an HTTP request and unwraps the standard `{ success, data, error }` envelope.
 *
 * - 当响应体包含 `success` 字段且为 `false` 时，直接抛出后端返回的 `error` 消息。
 * - 当遇到 Axios 网络/HTTP 非 2xx 异常时，优先提取服务端信封中的 `error` 文案。
 */
export async function requestEnvelope<T>(config: AxiosRequestConfig): Promise<T> {
  try {
    const response = await httpClient.request<ApiEnvelope<T> | T>(config);
    const body = response.data;
    if (body && typeof body === 'object' && 'success' in body) {
      const envelope = body as ApiEnvelope<T>;
      if (!envelope.success) {
        throw new Error(envelope.error || '服务端返回失败状态');
      }
      return envelope.data as T;
    }
    return body as T;
  } catch (err: unknown) {
    if (axios.isAxiosError(err)) {
      const respData = err.response?.data as ApiEnvelope<unknown> | undefined;
      const msg =
        respData?.error ||
        (typeof err.response?.data === 'string' && err.response.data) ||
        err.message ||
        '网络请求异常';
      throw new Error(msg);
    }
    if (err instanceof Error) {
      throw err;
    }
    throw new Error('未知请求错误');
  }
}

/**
 * 兼容数组直出与 `{ items: T[] }` 分页包装的列表解包工具。
 * Normalizes list payloads that may be either a bare array or `{ items: T[] }`.
 */
export function unwrapList<T>(payload: T[] | { items?: T[] } | null | undefined): T[] {
  if (Array.isArray(payload)) return payload;
  if (payload && typeof payload === 'object' && Array.isArray(payload.items)) {
    return payload.items;
  }
  return [];
}

/**
 * 从 HTTP `Content-Disposition` 响应头解析下载文件名（支持 RFC 5987 `filename*` 与普通 `filename`）。
 * Parses attachment filename from `Content-Disposition` header with fallback filename.
 */
function parseContentDispositionFilename(
  headerValue: string | undefined,
  fallbackFilename: string
): string {
  if (!headerValue) return fallbackFilename;
  const utf8Match = /filename\*=UTF-8''([^;\s]+)/i.exec(headerValue);
  if (utf8Match?.[1]) {
    try {
      return decodeURIComponent(utf8Match[1]);
    } catch {
      return utf8Match[1];
    }
  }
  const plainMatch = /filename="?([^";\n]+)"?/i.exec(headerValue);
  if (plainMatch?.[1]) {
    return plainMatch[1].trim();
  }
  return fallbackFilename;
}

/**
 * 通过 Blob 请求下载导出文件（Markdown / HTML 质量报告），避免页面跳转丢失上下文。
 * Downloads a file attachment via Axios `blob` response and triggers a browser save dialog.
 */
export async function downloadBlobFile(
  url: string,
  fallbackFilename: string
): Promise<{ filename: string; contentType: string; sizeBytes: number }> {
  try {
    const response = await httpClient.get<Blob>(url, {
      responseType: 'blob',
      headers: { Accept: '*/*' },
    });
    const contentType =
      String(response.headers['content-type'] || response.data.type || 'application/octet-stream');
    const disposition =
      typeof response.headers['content-disposition'] === 'string'
        ? response.headers['content-disposition']
        : undefined;
    const filename = parseContentDispositionFilename(disposition, fallbackFilename);

    // 若服务端返回了 JSON 错误信封但状态码为 200，拦截并提示具体错误
    if (contentType.includes('application/json')) {
      const text = await response.data.text();
      try {
        const parsed = JSON.parse(text) as ApiEnvelope<unknown>;
        if (parsed && typeof parsed === 'object' && parsed.success === false) {
          throw new Error(parsed.error || '报告导出失败');
        }
      } catch (innerErr) {
        if (innerErr instanceof Error && innerErr.message !== 'Unexpected end of JSON input') {
          throw innerErr;
        }
      }
    }

    const blob = new Blob([response.data], { type: contentType });
    const objectUrl = window.URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = objectUrl;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.setTimeout(() => window.URL.revokeObjectURL(objectUrl), 2000);

    return {
      filename,
      contentType,
      sizeBytes: blob.size,
    };
  } catch (err: unknown) {
    if (axios.isAxiosError(err) && err.response?.data instanceof Blob) {
      try {
        const text = await err.response.data.text();
        const parsed = JSON.parse(text) as ApiEnvelope<unknown>;
        if (parsed?.error) throw new Error(parsed.error);
      } catch (innerErr) {
        if (innerErr instanceof Error && innerErr.message) {
          throw innerErr;
        }
      }
    }
    if (err instanceof Error) throw err;
    throw new Error('文件导出请求失败');
  }
}
