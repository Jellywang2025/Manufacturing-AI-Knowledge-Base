import { Button, Dropdown } from 'antd';
import { Download } from 'lucide-react';
import { Feedback } from '../../../components/Controls';
import { useMutation } from '../../../lib/use-resource';

const formatLabels = { pdf: 'PDF', docx: 'Word', xlsx: 'Excel', md: 'Markdown', json: 'JSON' };
export type ExportFormat = keyof typeof formatLabels;

export function DocumentExport<Format extends ExportFormat>({ formats, download, label = '导出' }: {
  formats: readonly Format[]; download: (format: Format) => Promise<void>; label?: string;
}) {
  const action = useMutation();
  return <>
    <Dropdown trigger={['click']} menu={{ items: formats.map((format) => ({
      key: format, label: formatLabels[format],
      onClick: () => void action.run(() => download(format), `${formatLabels[format]} 文件已导出。`),
    })) }}>
      <Button icon={<Download size={15} />} loading={action.pending}>{label}</Button>
    </Dropdown>
    <Feedback {...action.result} />
  </>;
}
