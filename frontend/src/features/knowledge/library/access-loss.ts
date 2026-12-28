import { useEffect } from 'react';
import { ApiError } from '../../../lib/api';

export function isDocumentAccessDenied(status?: number) {
  return status === 401 || status === 403 || status === 404;
}

export function useDocumentAccessLoss(
  { error, errorStatus }: { error?: string; errorStatus?: number },
  onAccessLost?: (message: string) => void,
) {
  useEffect(() => {
    if (error && isDocumentAccessDenied(errorStatus)) onAccessLost?.(error);
  }, [error, errorStatus, onAccessLost]);
}

export async function documentOperation<T>(
  run: () => Promise<T>,
  onAccessLost?: (message: string) => void,
): Promise<T> {
  try {
    return await run();
  } catch (error) {
    if (error instanceof ApiError && isDocumentAccessDenied(error.status)) onAccessLost?.(error.message);
    throw error;
  }
}
