import { useEffect, useState } from 'react';
import { fetchBlobUrl } from '../../api';
import { idCardRequests, type IdCardRequest } from './idCardRequests';
import { Skeleton } from '../ui/Skeleton';

function PreviewPage({ path, label }: { path: string; label: string }) {
  const [src, setSrc] = useState('');
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    let alive = true;
    let made = '';
    setSrc('');
    setFailed(false);
    fetchBlobUrl(path)
      .then((url) => {
        made = url;
        if (alive) setSrc(url);
        else URL.revokeObjectURL(url);
      })
      .catch(() => alive && setFailed(true));
    return () => {
      alive = false;
      if (made) URL.revokeObjectURL(made);
    };
  }, [path]);
  return (
    <figure className="idt-preview-page">
      {failed ? <p className="tp-error">Could not load this side.</p> : src ? <img src={src} alt={label} /> : <Skeleton height="260px" />}
      <figcaption>{label}</figcaption>
    </figure>
  );
}

/** Pictures of the stored print PDF itself, one card at a time, so the office sees what will print. */
export function PrintPreview({ req }: { req: IdCardRequest }) {
  const [card, setCard] = useState(0);
  const version = req.print_version || 1;
  const sides = req.print_metadata?.include_back ? 2 : 1;
  const total = Math.max(1, Math.floor((req.print_page_count || 1) / sides));
  const current = Math.min(card, total - 1);
  return (
    <div className="idt-preview">
      <div className="idt-row idt-row-split">
        <b>
          Card {current + 1} of {total}
        </b>
        {total > 1 && (
          <span className="idt-row">
            <button type="button" className="tp-btn tp-btn-sm" disabled={current === 0} onClick={() => setCard(current - 1)}>
              Previous
            </button>
            <button type="button" className="tp-btn tp-btn-sm" disabled={current === total - 1} onClick={() => setCard(current + 1)}>
              Next
            </button>
          </span>
        )}
      </div>
      <div className="idt-preview-pages">
        <PreviewPage path={idCardRequests.previewPath(req.id, version, current * sides + 1)} label="Front" />
        {sides === 2 && <PreviewPage path={idCardRequests.previewPath(req.id, version, current * sides + 2)} label="Back" />}
      </div>
      <small className="tp-note">
        Shown with {req.print_metadata?.bleed_mm || 0} mm on each side that is cut off after printing.
      </small>
    </div>
  );
}
