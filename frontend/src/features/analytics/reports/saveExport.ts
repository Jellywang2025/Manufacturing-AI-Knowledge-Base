export type PublishExport = (deliver: () => void) => Promise<void>;

export async function saveExport(response: Response, name: string, signal?: AbortSignal, publish?: PublishExport) {
  const file = await response.blob();
  signal?.throwIfAborted();
  let delivered = false;
  const deliver = () => {
    signal?.throwIfAborted();
    if (delivered) return;
    delivered = true;
    const url = URL.createObjectURL(file);
    const link = document.createElement('a');
    link.href = url;
    link.download = name;
    document.body.append(link);
    try {
      link.click();
    } finally {
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    }
  };
  if (publish) {
    await publish(deliver);
    signal?.throwIfAborted();
  } else {
    deliver();
  }
}
