import { Button, Dropdown } from 'antd';
import { Download } from 'lucide-react';
import { Feedback } from '../../../components/Controls';
import { useMutation } from '../../../lib/use-resource';

const formatLabels = { pdf: 'PDF', docx: 'Word', xlsx: 'Excel', md: 'Markdown', json: 'JSON' };
export type ExportFormat = keyof typeof formatLabels;
export type ExportFeedback = { pending?: boolean; error?: string; message?: string };

type ExportAction<Format> = { download: (format: Format) => Promise<void>; controlled?: never }
  | { download?: never; controlled: ExportFeedback & { run: (format: Format, success: string) => Promise<void> } };

export function DocumentExport<Format extends ExportFormat>({ formats, download, label = '导出', controlled }: {
  formats: readonly Format[]; label?: string;
} & ExportAction<Format>) {
  const action = useMutation();
  const feedback = controlled ?? { pending: action.pending, ...action.result };
  return <>
    <Dropdown trigger={['click']} menu={{ items: formats.map((format) => ({
      key: format, label: formatLabels[format],
      onClick: () => {
        const success = `${formatLabels[format]} 文件已导出。`;
        if (controlled) void controlled.run(format, success);
        else void action.run(() => download(format), success);
      },
    })) }}>
      <Button icon={<Download size={15} />} loading={feedback.pending}>{label}</Button>
    </Dropdown>
    <Feedback error={feedback.error} message={feedback.message} />
  </>;
}
