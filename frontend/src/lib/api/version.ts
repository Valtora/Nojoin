import type { UpdateNotice, UpdateNoticeAction, VersionInfo } from "@/types";
import api from "./client";

export const getVersion = async (
  options?: { refresh?: boolean },
): Promise<VersionInfo> => {
  const response = await api.get<VersionInfo>("/version", {
    params: options?.refresh ? { refresh: true } : undefined,
  });
  return response.data;
};

/**
 * Asks in the background whether a newer release is out. A refused session
 * rejects here like any other failure, instead of reaching the client's
 * handler, which would take a page left open overnight to the sign-in page and
 * whatever was half typed on it with it.
 */
export const getUpdateNotice = async (): Promise<UpdateNotice> => {
  const response = await api.get<UpdateNotice>("/version/update-notice", {
    validateStatus: (status) =>
      (status >= 200 && status < 300) || status === 401 || status === 403,
  });
  if (response.status >= 400) {
    throw new Error("The session can no longer check for updates.");
  }
  return response.data;
};

export const dismissUpdateNotice = async (
  action: UpdateNoticeAction,
  version: string,
): Promise<void> => {
  await api.post("/version/update-notice", { action, version });
};
