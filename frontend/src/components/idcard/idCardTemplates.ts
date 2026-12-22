import { api, download, getStoredToken, sendForm, toUrl } from '../../api';

export type CardType = 'STUDENT' | 'TEACHER';
export type TemplateOrientation = 'PORTRAIT' | 'LANDSCAPE';
export type TemplateStatus = 'DRAFT' | 'ACTIVE' | 'ARCHIVED';

export type TemplateFieldDef = {
  key: string;
  label: string;
  type: 'text' | 'photo';
};

export type TemplateLayoutElement = {
  id: string;
  type: 'text' | 'photo';
  field: string;
  label: string;
  x: number;
  y: number;
  w: number;
  h: number;
  fontSize?: number;
  fontWeight?: 'normal' | 'bold';
  color?: string;
  align?: 'left' | 'center' | 'right';
  multiline?: boolean;
  overflow?: 'shrink' | 'wrap' | 'ellipsis';
  crop?: 'cover' | 'contain';
};

export type TemplateLayout = {
  front: TemplateLayoutElement[];
  back: TemplateLayoutElement[];
};

export type IdCardTemplate = {
  id: string;
  school: string;
  school_name: string;
  school_code: string;
  card_type: CardType;
  name: string;
  version: number;
  status: TemplateStatus;
  is_active: boolean;
  orientation: TemplateOrientation;
  width_mm: string;
  height_mm: string;
  bleed_mm: string;
  safe_margin_mm: string;
  front_content_type: string;
  front_page: number;
  front_page_count: number;
  front_width_px: number | null;
  front_height_px: number | null;
  front_artwork_url: string | null;
  back_content_type: string;
  back_page: number;
  back_page_count: number;
  back_width_px: number | null;
  back_height_px: number | null;
  back_artwork_url: string | null;
  layout: TemplateLayout;
  notes: string;
  warnings: string[];
  activated_at: string | null;
  created_at: string;
  updated_at: string;
};

export type FieldCatalog = Record<CardType, { fields: TemplateFieldDef[]; sample: Record<string, string | boolean> }>;

export const idCardTemplatesApi = {
  list: (params: Record<string, string> = {}) =>
    api<{ results: IdCardTemplate[] }>(`/id-card-templates/?${new URLSearchParams(params)}`),
  fields: () => api<FieldCatalog>('/id-card-templates/fields/'),
  create: (body: {
    school: string;
    card_type: CardType;
    name: string;
    orientation: TemplateOrientation;
    width_mm?: string;
    height_mm?: string;
    bleed_mm?: string;
    safe_margin_mm?: string;
  }) => api<IdCardTemplate>('/id-card-templates/', { method: 'POST', body: JSON.stringify(body) }),
  update: (id: string, body: Partial<IdCardTemplate>) =>
    api<IdCardTemplate>(`/id-card-templates/${id}/`, { method: 'PATCH', body: JSON.stringify(body) }),
  uploadArtwork: (id: string, side: 'front' | 'back', file: File, page?: number) => {
    const fd = new FormData();
    fd.append('side', side);
    fd.append('file', file);
    if (page !== undefined) fd.append('page', String(page));
    return sendForm<IdCardTemplate>(`/id-card-templates/${id}/artwork/`, fd);
  },
  activate: (id: string) =>
    api<IdCardTemplate>(`/id-card-templates/${id}/activate/`, { method: 'POST' }),
  clone: (id: string) =>
    api<IdCardTemplate>(`/id-card-templates/${id}/clone/`, { method: 'POST' }),
  downloadPreviewPdf: (tpl: IdCardTemplate) =>
    download(`/id-card-templates/${tpl.id}/preview-pdf/`, `${tpl.school_code}-${tpl.card_type.toLowerCase()}-v${tpl.version}-preview.pdf`),
};

export type BatchOptions = { layout?: 'cards' | 'a4'; class_name?: string; section?: string };

/** Combined PDF of several requests. Returns how many cards and pages it holds. */
export async function downloadBatchPdf(
  requestIds: string[],
  options: BatchOptions = {},
): Promise<{ cards: number; pages: number }> {
  const headers = new Headers({ 'Content-Type': 'application/json' });
  const access = await getStoredToken('access');
  if (access) headers.set('Authorization', `Bearer ${access}`);
  const res = await fetch(toUrl('/id-card-requests/batch-pdf/'), {
    method: 'POST',
    headers,
    body: JSON.stringify({ request_ids: requestIds, ...options }),
  });
  if (!res.ok) {
    const data = await res.json().catch(() => ({}));
    const message = [data?.detail, data?.request_ids].flat().find((m) => typeof m === 'string');
    throw new Error(message || 'Could not make the combined PDF.');
  }
  const blob = await res.blob();
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = `id-cards-${options.layout === 'a4' ? 'a4-sheets' : 'cards'}-${requestIds.length}.pdf`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
  return {
    cards: Number(res.headers.get('X-Print-Card-Count')) || 0,
    pages: Number(res.headers.get('X-Print-Page-Count')) || 0,
  };
}
