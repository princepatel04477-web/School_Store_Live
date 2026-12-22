import { useEffect, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { ApiError, fetchProtectedBlobUrl } from '../../api';
import {
  idCardTemplatesApi,
  type CardType,
  type IdCardTemplate,
  type TemplateLayout,
  type TemplateLayoutElement,
  type TemplateOrientation,
} from './idCardTemplates';
import { Download, Plus, Trash2 } from '../ui/icons';
import { Skeleton } from '../ui/Skeleton';
import './idCardTemplates.css';

/** Artwork covers the card and its bleed, as in the PDF. The canvas cuts it at the trim line. */
function ArtworkImage({ url, alt, bleedX, bleedY }: { url: string | null; alt: string; bleedX: number; bleedY: number }) {
  const [src, setSrc] = useState('');
  useEffect(() => {
    let alive = true;
    let objUrl = '';
    setSrc('');
    if (url) {
      fetchProtectedBlobUrl(url)
        .then((u) => {
          objUrl = u;
          if (alive) setSrc(u);
        })
        .catch(() => undefined);
    }
    return () => {
      alive = false;
      if (objUrl) URL.revokeObjectURL(objUrl);
    };
  }, [url]);
  if (!src) return null;
  return (
    <img
      src={src}
      alt={alt}
      className="idt-canvas-bg"
      style={{ left: `${-bleedX}%`, top: `${-bleedY}%`, width: `${100 + 2 * bleedX}%`, height: `${100 + 2 * bleedY}%` }}
    />
  );
}

/** Keeps a photo frame the same shape when a w x h card is turned to h x w, so heads are not cut off. */
export function turnPhoto(el: TemplateLayoutElement, w: number, h: number): TemplateLayoutElement {
  if (el.type !== 'photo') return el;
  const shape = (el.w * w) / (el.h * h);
  let height = el.h;
  let width = (height * w * shape) / h;
  if (width > 1) {
    height /= width;
    width = 1;
  }
  const middle = el.x + el.w / 2;
  const x = Math.min(Math.max(0, middle - width / 2), 1 - width);
  const round = (n: number) => Math.floor(n * 10000) / 10000;
  return { ...el, x: round(x), w: round(width), h: round(height) };
}

export function IdCardTemplateEditor({
  schoolId,
  schoolName,
}: {
  schoolId: string;
  schoolName: string;
}) {
  const queryClient = useQueryClient();
  const [cardType, setCardType] = useState<CardType>('STUDENT');
  const [selectedId, setSelectedId] = useState<string>('');
  const [side, setSide] = useState<'front' | 'back'>('front');
  const [selectedElId, setSelectedElId] = useState<string>('');
  const [showSample, setShowSample] = useState(true);
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');

  // Editable draft copy
  const [name, setName] = useState('');
  const [orientation, setOrientation] = useState<TemplateOrientation>('PORTRAIT');
  const [widthMm, setWidthMm] = useState('53.98');
  const [heightMm, setHeightMm] = useState('85.60');
  const [bleedMm, setBleedMm] = useState('2.00');
  const [safeMarginMm, setSafeMarginMm] = useState('3.00');
  const [frontPage, setFrontPage] = useState(1);
  const [backPage, setBackPage] = useState(1);
  const [layout, setLayout] = useState<TemplateLayout>({ front: [], back: [] });

  const fieldsQ = useQuery({
    queryKey: ['id-card-template-fields'],
    queryFn: () => idCardTemplatesApi.fields(),
    staleTime: 10 * 60_000,
  });

  const listQ = useQuery({
    queryKey: ['id-card-templates', schoolId, cardType],
    queryFn: () => idCardTemplatesApi.list({ school: schoolId, card_type: cardType }),
    enabled: Boolean(schoolId),
  });
  const versions = listQ.data?.results || [];
  const activeTpl = versions.find((t) => t.id === selectedId) || versions.find((t) => t.is_active) || versions[0] || null;
  const isDraft = activeTpl?.status === 'DRAFT';

  useEffect(() => {
    if (!activeTpl) return;
    setSelectedId(activeTpl.id);
    setName(activeTpl.name);
    setOrientation(activeTpl.orientation);
    setWidthMm(String(activeTpl.width_mm));
    setHeightMm(String(activeTpl.height_mm));
    setBleedMm(String(activeTpl.bleed_mm));
    setSafeMarginMm(String(activeTpl.safe_margin_mm));
    setFrontPage(activeTpl.front_page || 1);
    setBackPage(activeTpl.back_page || 1);
    setLayout(activeTpl.layout || { front: [], back: [] });
    const first = (activeTpl.layout?.[side] || [])[0];
    setSelectedElId(first?.id || '');
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeTpl?.id, activeTpl?.updated_at]);

  const refresh = (nextId?: string) => {
    queryClient.invalidateQueries({ queryKey: ['id-card-templates', schoolId] });
    queryClient.invalidateQueries({ queryKey: ['io-school', schoolId] });
    queryClient.invalidateQueries({ queryKey: ['io-schools'] });
    if (nextId) setSelectedId(nextId);
  };

  const createDraft = useMutation({
    mutationFn: () =>
      idCardTemplatesApi.create({
        school: schoolId,
        card_type: cardType,
        name: `${schoolName} ${cardType === 'TEACHER' ? 'Teacher' : 'Student'} Card`,
        orientation: 'PORTRAIT',
      }),
    onSuccess: (created) => {
      setError('');
      setNotice(`Draft v${created.version} created. Upload artwork and adjust fields, then activate.`);
      refresh(created.id);
    },
    onError: (err) => setError(err instanceof ApiError ? err.message : 'Could not create template draft.'),
  });

  const persist = () =>
    idCardTemplatesApi.update(activeTpl!.id, {
      name: name.trim(),
      orientation,
      width_mm: widthMm,
      height_mm: heightMm,
      bleed_mm: bleedMm,
      safe_margin_mm: safeMarginMm,
      front_page: frontPage,
      back_page: backPage,
      layout,
    });
  // Artwork, preview and activation work on what the server holds, so the changes on screen go first.
  const persistDraft = async () => {
    if (isDraft) await persist();
  };

  const saveDraft = useMutation({
    mutationFn: persist,
    onSuccess: () => {
      setError('');
      setNotice('Draft saved.');
      refresh();
    },
    onError: (err) => setError(err instanceof ApiError ? err.message : 'Could not save draft.'),
  });

  const uploadArtwork = useMutation({
    mutationFn: async ({ targetSide, file }: { targetSide: 'front' | 'back'; file: File }) => {
      await persistDraft();
      return idCardTemplatesApi.uploadArtwork(activeTpl!.id, targetSide, file, 1);
    },
    onSuccess: (_tpl, vars) => {
      setError('');
      setNotice(`${vars.targetSide === 'front' ? 'Front' : 'Back'} artwork uploaded.`);
      refresh();
    },
    onError: (err) => setError(err instanceof ApiError ? err.message : 'Could not upload artwork.'),
  });

  const activate = useMutation({
    mutationFn: async () => {
      await persistDraft();
      return idCardTemplatesApi.activate(activeTpl!.id);
    },
    onSuccess: (tpl) => {
      setError('');
      setNotice(`Version v${tpl.version} is now active for new ${cardType.toLowerCase()} requests.`);
      refresh(tpl.id);
    },
    onError: (err) => setError(err instanceof ApiError ? err.message : 'Could not activate template.'),
  });

  const cloneTpl = useMutation({
    mutationFn: () => idCardTemplatesApi.clone(activeTpl!.id),
    onSuccess: (tpl) => {
      setError('');
      setNotice(`Cloned into editable draft v${tpl.version}.`);
      refresh(tpl.id);
    },
    onError: (err) => setError(err instanceof ApiError ? err.message : 'Could not clone template.'),
  });

  const previewPdf = useMutation({
    mutationFn: async () => {
      await persistDraft();
      await idCardTemplatesApi.downloadPreviewPdf(activeTpl!);
    },
    onSuccess: () => {
      setError('');
      refresh();
    },
    onError: (err) => setError(err instanceof Error ? err.message : 'Could not make the sample PDF.'),
  });

  const sideElements = layout[side] || [];
  const selectedEl = sideElements.find((e) => e.id === selectedElId) || null;
  const fieldDefs = fieldsQ.data?.[cardType]?.fields || [];
  const sampleData = fieldsQ.data?.[cardType]?.sample || {};

  const updateSelectedEl = (patch: Partial<TemplateLayoutElement>) => {
    if (!selectedEl || !isDraft) return;
    setLayout((prev) => ({
      ...prev,
      [side]: prev[side].map((el) => (el.id === selectedEl.id ? { ...el, ...patch } : el)),
    }));
  };

  const addElement = (fieldKey: string) => {
    if (!isDraft) return;
    const def = fieldDefs.find((f) => f.key === fieldKey);
    if (!def) return;
    const id = `${side}-${fieldKey}-${Date.now()}`;
    const newEl: TemplateLayoutElement =
      def.type === 'photo'
        ? { id, type: 'photo', field: def.key, label: def.label, x: 0.25, y: 0.2, w: 0.5, h: 0.35, crop: 'cover' }
        : {
            id,
            type: 'text',
            field: def.key,
            label: def.label,
            x: 0.1,
            y: 0.6,
            w: 0.8,
            h: 0.06,
            fontSize: 8.5,
            fontWeight: 'normal',
            color: '#111827',
            align: 'left',
            multiline: false,
            overflow: 'shrink',
          };
    setLayout((prev) => ({ ...prev, [side]: [...prev[side], newEl] }));
    setSelectedElId(id);
  };

  const removeSelectedEl = () => {
    if (!selectedEl || !isDraft) return;
    setLayout((prev) => ({ ...prev, [side]: prev[side].filter((el) => el.id !== selectedEl.id) }));
    setSelectedElId('');
  };

  const aspectW = Math.max(20, Number(widthMm) || 53.98);
  const aspectH = Math.max(20, Number(heightMm) || 85.6);
  const bleed = Math.max(0, Number(bleedMm) || 0);
  const safePctX = (Math.max(0, Number(safeMarginMm) || 0) / aspectW) * 100;
  const safePctY = (Math.max(0, Number(safeMarginMm) || 0) / aspectH) * 100;

  return (
    <div className="idt-root">
      <div className="tp-sections" role="tablist" aria-label="Card type">
        {(['STUDENT', 'TEACHER'] as CardType[]).map((t) => (
          <button
            key={t}
            type="button"
            role="tab"
            aria-pressed={cardType === t}
            aria-selected={cardType === t}
            onClick={() => {
              setCardType(t);
              setSelectedId('');
              setNotice('');
              setError('');
            }}
          >
            {t === 'STUDENT' ? 'Student card template' : 'Teacher card template'}
          </button>
        ))}
      </div>

      {notice && <p className="tp-ok" role="status">{notice}</p>}
      {error && <p className="tp-error" role="alert">{error}</p>}

      {listQ.isLoading ? (
        <div className="tp-skeleton-list" role="status" aria-label="Loading templates">
          <Skeleton height="120px" />
          <Skeleton height="320px" />
        </div>
      ) : !activeTpl ? (
        <div className="tp-empty">
          <b>No {cardType.toLowerCase()} template configured for {schoolName}</b>
          <p>Create a draft to upload front/back PNG, JPEG, or PDF artwork and map card fields.</p>
          <button
            type="button"
            className="tp-btn tp-btn-primary tp-btn-sm"
            disabled={createDraft.isPending}
            onClick={() => createDraft.mutate()}
          >
            <Plus width={15} height={15} /> Create draft template
          </button>
        </div>
      ) : (
        <>
          <div className="idt-card">
            <div className="idt-head">
              <div className="idt-versions">
                {versions.map((v) => (
                  <button
                    key={v.id}
                    type="button"
                    className={`idt-ver-btn ${v.id === activeTpl.id ? 'is-selected' : ''}`}
                    onClick={() => setSelectedId(v.id)}
                  >
                    <span>v{v.version}</span>
                    <span
                      className={`idt-badge ${
                        v.is_active ? 'idt-badge-active' : v.status === 'DRAFT' ? 'idt-badge-draft' : ''
                      }`}
                    >
                      {v.is_active ? 'Active' : v.status}
                    </span>
                  </button>
                ))}
              </div>
              <div className="idt-actions">
                <button
                  type="button"
                  className="tp-btn tp-btn-sm"
                  disabled={cloneTpl.isPending}
                  onClick={() => cloneTpl.mutate()}
                >
                  Clone to new draft
                </button>
                <button
                  type="button"
                  className="tp-btn tp-btn-sm"
                  disabled={createDraft.isPending}
                  onClick={() => createDraft.mutate()}
                >
                  <Plus width={14} height={14} /> Blank draft
                </button>
              </div>
            </div>

            {activeTpl.warnings?.length > 0 && (
              <div className="idt-warn">
                {activeTpl.warnings.map((w, i) => (
                  <div key={i}>{w}</div>
                ))}
              </div>
            )}

            {!isDraft && (
              <p className="tp-note">
                This version is {activeTpl.status.toLowerCase()} and locked so past orders keep their exact design. Clone to edit a new version.
              </p>
            )}

            <div className="tp-row">
              <label className="tp-field">
                <span>Template name</span>
                <input value={name} disabled={!isDraft} onChange={(e) => setName(e.target.value)} maxLength={120} />
              </label>
              <label className="tp-field">
                <span>Orientation</span>
                <select
                  value={orientation}
                  disabled={!isDraft}
                  onChange={(e) => {
                    const next = e.target.value as TemplateOrientation;
                    setOrientation(next);
                    const w = Number(widthMm);
                    const h = Number(heightMm);
                    if ((next === 'LANDSCAPE' && w < h) || (next === 'PORTRAIT' && w > h)) {
                      setWidthMm(heightMm);
                      setHeightMm(widthMm);
                      setLayout((prev) => ({
                        front: prev.front.map((el) => turnPhoto(el, w, h)),
                        back: prev.back.map((el) => turnPhoto(el, w, h)),
                      }));
                    }
                  }}
                >
                  <option value="PORTRAIT">Portrait</option>
                  <option value="LANDSCAPE">Landscape</option>
                </select>
              </label>
            </div>

            <div className="idt-dims">
              <label className="tp-field">
                <span>Width (mm)</span>
                <input type="number" step="0.01" disabled={!isDraft} value={widthMm} onChange={(e) => setWidthMm(e.target.value)} />
              </label>
              <label className="tp-field">
                <span>Height (mm)</span>
                <input type="number" step="0.01" disabled={!isDraft} value={heightMm} onChange={(e) => setHeightMm(e.target.value)} />
              </label>
              <label className="tp-field">
                <span>Bleed (mm)</span>
                <input type="number" step="0.1" disabled={!isDraft} value={bleedMm} onChange={(e) => setBleedMm(e.target.value)} />
              </label>
              <label className="tp-field">
                <span>Safe margin (mm)</span>
                <input type="number" step="0.1" disabled={!isDraft} value={safeMarginMm} onChange={(e) => setSafeMarginMm(e.target.value)} />
              </label>
            </div>

            <div className="tp-row">
              <label className="tp-field">
                <span>Front artwork (PNG / JPG / PDF)</span>
                <input
                  type="file"
                  accept="image/png,image/jpeg,application/pdf"
                  disabled={!isDraft || uploadArtwork.isPending}
                  onChange={(e) => {
                    const f = e.target.files?.[0];
                    if (f) uploadArtwork.mutate({ targetSide: 'front', file: f });
                    e.target.value = '';
                  }}
                />
                {activeTpl.front_page_count > 1 && (
                  <small>
                    PDF page:{' '}
                    <input
                      type="number"
                      min={1}
                      max={activeTpl.front_page_count}
                      value={frontPage}
                      disabled={!isDraft}
                      style={{ width: 64, minHeight: 28, display: 'inline-block' }}
                      onChange={(e) => setFrontPage(Number(e.target.value) || 1)}
                    />{' '}
                    of {activeTpl.front_page_count}
                  </small>
                )}
              </label>

              <label className="tp-field">
                <span>Back artwork (optional)</span>
                <input
                  type="file"
                  accept="image/png,image/jpeg,application/pdf"
                  disabled={!isDraft || uploadArtwork.isPending}
                  onChange={(e) => {
                    const f = e.target.files?.[0];
                    if (f) uploadArtwork.mutate({ targetSide: 'back', file: f });
                    e.target.value = '';
                  }}
                />
                {activeTpl.back_page_count > 1 && (
                  <small>
                    PDF page:{' '}
                    <input
                      type="number"
                      min={1}
                      max={activeTpl.back_page_count}
                      value={backPage}
                      disabled={!isDraft}
                      style={{ width: 64, minHeight: 28, display: 'inline-block' }}
                      onChange={(e) => setBackPage(Number(e.target.value) || 1)}
                    />{' '}
                    of {activeTpl.back_page_count}
                  </small>
                )}
              </label>
            </div>
          </div>

          <div className="idt-card">
            <div className="idt-head">
              <div className="tp-sections" style={{ marginBottom: 0 }}>
                <button type="button" aria-pressed={side === 'front'} onClick={() => setSide('front')}>
                  Front side ({layout.front.length})
                </button>
                <button type="button" aria-pressed={side === 'back'} onClick={() => setSide('back')}>
                  Back side ({layout.back.length})
                </button>
              </div>
              <label style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontSize: 13 }}>
                <input type="checkbox" checked={showSample} onChange={(e) => setShowSample(e.target.checked)} />
                Show sample data
              </label>
            </div>

            <div className="idt-editor-grid">
              <div className="idt-canvas-wrap">
                <div
                  className="idt-canvas"
                  style={{ aspectRatio: `${aspectW} / ${aspectH}` }}
                  aria-label={`${side} template canvas`}
                >
                  <ArtworkImage
                    url={side === 'front' ? activeTpl.front_artwork_url : activeTpl.back_artwork_url}
                    alt={`${side} artwork`}
                    bleedX={(bleed / aspectW) * 100}
                    bleedY={(bleed / aspectH) * 100}
                  />
                  <div
                    className="idt-safe-guide"
                    style={{
                      left: `${safePctX}%`,
                      top: `${safePctY}%`,
                      right: `${safePctX}%`,
                      bottom: `${safePctY}%`,
                    }}
                  />
                  {sideElements.map((el) => {
                    const text =
                      el.field === 'school_name'
                        ? schoolName
                        : String(sampleData[el.field] ?? el.label);
                    return (
                      <div
                        key={el.id}
                        role="button"
                        tabIndex={0}
                        className={`idt-el ${el.type === 'photo' ? 'idt-el-photo' : ''} ${
                          el.id === selectedElId ? 'is-selected' : ''
                        }`}
                        style={{
                          left: `${el.x * 100}%`,
                          top: `${el.y * 100}%`,
                          width: `${el.w * 100}%`,
                          height: `${el.h * 100}%`,
                          justifyContent:
                            el.type === 'photo' || el.align === 'center'
                              ? 'center'
                              : el.align === 'right'
                              ? 'flex-end'
                              : 'flex-start',
                          color: el.color || '#111827',
                          fontWeight: el.fontWeight === 'bold' ? 700 : 400,
                          textAlign: el.align || 'left',
                          // Points to millimetres, then to a share of the card width: same size as in print.
                          fontSize: el.type === 'photo' ? undefined : `${((el.fontSize ?? 8.5) * 35.28) / aspectW}cqw`,
                          whiteSpace: el.multiline || el.overflow === 'wrap' ? 'normal' : 'nowrap',
                        }}
                        onClick={() => setSelectedElId(el.id)}
                        onKeyDown={(e) => e.key === 'Enter' && setSelectedElId(el.id)}
                      >
                        {el.type === 'photo' ? 'PHOTO' : showSample ? text : el.label}
                      </div>
                    );
                  })}
                </div>
                <small className="tp-note">
                  The dashed line marks the {safeMarginMm} mm safe area. Finished card: {widthMm} x {heightMm} mm. Make the
                  artwork {(aspectW + 2 * bleed).toFixed(2)} x {(aspectH + 2 * bleed).toFixed(2)} mm, which includes{' '}
                  {bleed} mm on each side that is cut off. The sample PDF shows the exact print.
                </small>
              </div>

              <div className="idt-controls">
                <div>
                  <b style={{ fontSize: 13 }}>Elements on {side}</b>
                  <div className="idt-field-list" style={{ marginTop: 6 }}>
                    {sideElements.map((el) => (
                      <button
                        key={el.id}
                        type="button"
                        className={`idt-field-chip ${el.id === selectedElId ? 'is-selected' : ''}`}
                        onClick={() => setSelectedElId(el.id)}
                      >
                        {el.label}
                      </button>
                    ))}
                  </div>
                </div>

                {isDraft && (
                  <label className="tp-field">
                    <span>Add field to {side}</span>
                    <select
                      defaultValue=""
                      onChange={(e) => {
                        if (e.target.value) addElement(e.target.value);
                        e.target.value = '';
                      }}
                    >
                      <option value="">Choose field...</option>
                      {fieldDefs.map((f) => (
                        <option key={f.key} value={f.key}>
                          {f.label} ({f.type})
                        </option>
                      ))}
                    </select>
                  </label>
                )}

                {selectedEl && (
                  <div className="idt-card" style={{ padding: 10 }}>
                    <div className="idt-head">
                      <b>{selectedEl.label}</b>
                      {isDraft && (
                        <button type="button" className="tp-btn tp-btn-sm" onClick={removeSelectedEl}>
                          <Trash2 width={14} height={14} /> Remove
                        </button>
                      )}
                    </div>
                    <div className="idt-coords">
                      {(['x', 'y', 'w', 'h'] as const).map((k) => (
                        <label key={k} className="tp-field">
                          <span>{k.toUpperCase()}</span>
                          <input
                            type="number"
                            step="0.01"
                            min="0"
                            max="1"
                            disabled={!isDraft}
                            value={selectedEl[k]}
                            onChange={(e) => updateSelectedEl({ [k]: Number(e.target.value) })}
                          />
                        </label>
                      ))}
                    </div>
                    {selectedEl.type === 'photo' ? (
                      <label className="tp-field">
                        <span>Photo crop</span>
                        <select
                          disabled={!isDraft}
                          value={selectedEl.crop || 'cover'}
                          onChange={(e) => updateSelectedEl({ crop: e.target.value as 'cover' | 'contain' })}
                        >
                          <option value="cover">Cover (fill frame)</option>
                          <option value="contain">Contain (fit whole photo)</option>
                        </select>
                      </label>
                    ) : (
                      <>
                        <div className="tp-row">
                          <label className="tp-field">
                            <span>Font size (pt)</span>
                            <input
                              type="number"
                              step="0.5"
                              min="4"
                              max="48"
                              disabled={!isDraft}
                              value={selectedEl.fontSize ?? 8.5}
                              onChange={(e) => updateSelectedEl({ fontSize: Number(e.target.value) })}
                            />
                          </label>
                          <label className="tp-field">
                            <span>Color</span>
                            <input
                              type="color"
                              disabled={!isDraft}
                              value={selectedEl.color || '#111827'}
                              onChange={(e) => updateSelectedEl({ color: e.target.value })}
                            />
                          </label>
                        </div>
                        <div className="tp-row">
                          <label className="tp-field">
                            <span>Weight</span>
                            <select
                              disabled={!isDraft}
                              value={selectedEl.fontWeight || 'normal'}
                              onChange={(e) => updateSelectedEl({ fontWeight: e.target.value as 'normal' | 'bold' })}
                            >
                              <option value="normal">Normal</option>
                              <option value="bold">Bold</option>
                            </select>
                          </label>
                          <label className="tp-field">
                            <span>Align</span>
                            <select
                              disabled={!isDraft}
                              value={selectedEl.align || 'left'}
                              onChange={(e) => updateSelectedEl({ align: e.target.value as 'left' | 'center' | 'right' })}
                            >
                              <option value="left">Left</option>
                              <option value="center">Center</option>
                              <option value="right">Right</option>
                            </select>
                          </label>
                        </div>
                        <div className="tp-row">
                          <label className="tp-field">
                            <span>Overflow</span>
                            <select
                              disabled={!isDraft}
                              value={selectedEl.overflow || 'shrink'}
                              onChange={(e) => updateSelectedEl({ overflow: e.target.value as 'shrink' | 'wrap' | 'ellipsis' })}
                            >
                              <option value="shrink">Shrink to fit</option>
                              <option value="wrap">Wrap lines</option>
                              <option value="ellipsis">Ellipsis (...)</option>
                            </select>
                          </label>
                          <label className="tp-consent" style={{ alignSelf: 'end' }}>
                            <input
                              type="checkbox"
                              disabled={!isDraft}
                              checked={Boolean(selectedEl.multiline)}
                              onChange={(e) => updateSelectedEl({ multiline: e.target.checked })}
                            />
                            <span>Multiline</span>
                          </label>
                        </div>
                      </>
                    )}
                  </div>
                )}
              </div>
            </div>

            <div className="idt-actions">
              {isDraft && (
                <button
                  type="button"
                  className="tp-btn tp-btn-primary"
                  disabled={saveDraft.isPending}
                  onClick={() => saveDraft.mutate()}
                >
                  {saveDraft.isPending ? 'Saving...' : 'Save draft'}
                </button>
              )}
              <button
                type="button"
                className="tp-btn"
                disabled={previewPdf.isPending}
                onClick={() => previewPdf.mutate()}
              >
                <Download width={15} height={15} /> {previewPdf.isPending ? 'Building...' : 'Sample PDF preview'}
              </button>
              {isDraft && (
                <button
                  type="button"
                  className="tp-btn tp-btn-primary"
                  disabled={activate.isPending}
                  onClick={() => activate.mutate()}
                >
                  {activate.isPending ? 'Activating...' : 'Activate version'}
                </button>
              )}
            </div>
          </div>
        </>
      )}
    </div>
  );
}
