import type { Api } from '../../../lib/api';
import { useResource } from '../../../lib/use-resource';
import type { Profile } from '../../system/types';
import { activatePermission, canReadMapping } from './types';

// 历史版本不得复用当前生效版本编辑页的初次查询结果。
export const mappingHistoryRevision = (revision: number) => -revision - 1;

export function canRestoreMapping(profile: Profile) {
  return canReadMapping(profile) && (profile.is_fde_admin || profile.permissions.includes(activatePermission));
}

export function useMappingRestoreAccess(api: Api, enabled: boolean, revision: number) {
  const profile = useResource<Profile>(api, enabled ? '/auth/me' : null, mappingHistoryRevision(revision));
  return Boolean(enabled && !profile.error && profile.value && canRestoreMapping(profile.value));
}
