import { lazy, type ReactNode } from 'react';
import type { createReportDownload } from '../features/analytics/reports/api';
import type { createAttachmentTransfer } from '../features/fde-checklist/api';
import type { createLibraryTransfer } from '../features/knowledge/library/api';
import type { Profile, Workspace } from '../features/system/types';
import type { Api } from '../lib/api';

export type PageContext = {
  api: Api;
  signal: AbortSignal;
  token: string;
  logout: () => void;
  profile: Profile;
  workspace?: Workspace;
  workspaces: Workspace[];
  wrongWorkspace: boolean;
  allows: (permission: string) => boolean;
  onWorkspaceCreated: (workspace: Workspace) => void;
  attachmentTransfer: ReturnType<typeof createAttachmentTransfer>;
  libraryTransfer: ReturnType<typeof createLibraryTransfer>;
  reportDownload: ReturnType<typeof createReportDownload>;
};

export function page<Module>(load: () => Promise<Module>) {
  return function adaptPage<Props extends object>(
    select: (module: Module) => (props: Props) => ReactNode,
    adapt: (context: PageContext) => NoInfer<Props>,
  ) {
    return lazy(async () => {
      const View = select(await load());
      return { default: ({ context }: { context: PageContext }) => <View {...adapt(context)} /> };
    });
  };
}
