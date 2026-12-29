import type { TFunction } from 'i18next';
import { ApiError, NetworkError } from './client';

/** Maps any failure to a short, actionable, translated message. Codes come from the backend's {error} field. */
export function errorText(error: unknown, t: TFunction): string {
  if (error instanceof NetworkError) {
    return t('error.network');
  }
  if (error instanceof ApiError) {
    switch (error.code) {
      case 'unauthenticated':
      case 'session_expired':
        return t('error.sessionExpired');
      case 'invalid_credentials':
        return t('error.invalidCredentials');
      case 'invalid_setup_token':
        return t('error.invalidSetupToken');
      case 'invalid_current_password':
        return t('error.invalidCurrentPassword');
      case 'csrf_failed':
        return t('error.csrfFailed');
      case 'rate_limited':
        return t('error.rateLimited', { seconds: error.retryAfter ?? 60 });
      case 'runtime_unavailable':
        return t('error.runtimeUnavailable');
      case 'runtime_not_ready':
        return t('error.runtimeNotReady');
      case 'auth_unavailable':
        return t('error.authUnavailable');
      case 'invalid_request':
      case 'json_required':
      case 'bad_origin':
        return t('error.requestInvalid');
      case 'not_found':
        return t('error.notFound');
      case 'conflict':
        return t('error.conflict');
      case 'busy':
        return t('error.busy');
      case 'github_unavailable':
        return t('error.githubUnavailable');
      case 'memory_unavailable':
        return error.detail || t('error.memoryUnavailable');
      // The backend's detail is actionable runtime or policy text (it never contains a secret), so it is shown as is.
      case 'provider_error':
      case 'refused':
      case 'credentials_would_move':
      case 'invalid_settings':
        return error.detail || t('error.requestInvalid');
    }
    if (error.status >= 500) {
      return t('error.server');
    }
    return t('error.http', { status: error.status });
  }
  return t('error.unknown');
}
