import { api, download } from '../../api';

export type IdCardStatus = 'SENT' | 'NOT_SENT';
export type RequestStatus = 'NEW' | 'PRINTING' | 'DELIVERED' | 'CANCELLED';
export type PrintStatus = 'LEGACY' | 'INTAKE' | 'PENDING' | 'GENERATING' | 'READY' | 'NEEDS_TEMPLATE' | 'FAILED' | 'PURGED';

export type PrintVersion = {
  version: number;
  template_version: number | null;
  page_count: number;
  created_at: string;
  printed_at: string | null;
  available: boolean;
};

export type PrintClass = { class_name: string; section: string };

export type RequestStatusEvent = {
  id: string;
  from_status: string;
  to_status: string;
  note: string;
  changed_by_name: string;
  created_at: string;
};

export type RequestNotificationEvent = {
  id: string;
  recipient_email: string;
  recipient_role: 'SCHOOL' | 'TEACHER' | 'OFFICE';
  status: 'QUEUED' | 'SENDING' | 'SENT' | 'FAILED' | 'AMBIGUOUS' | 'SKIPPED';
  status_label: string;
  attempts: number;
  max_attempts: number;
  last_error: string;
  sent_at: string | null;
  created_at: string;
};

export type IdCardRequest = {
  id: string;
  request_number: string;
  teacher_card?: boolean;
  school: string;
  school_name: string;
  school_code?: string;
  branch: string | null;
  branch_name: string | null;
  city_name: string | null;
  template?: string | null;
  template_name?: string | null;
  template_version?: number | null;
  sent_by_name: string;
  note: string;
  status: RequestStatus;
  status_label: string;
  office_note: string;
  status_changed_by_name?: string;
  status_changed_at?: string | null;
  print_status?: PrintStatus;
  print_status_label?: string;
  print_error?: string;
  print_page_count?: number;
  print_generated_at?: string | null;
  print_version?: number;
  print_metadata?: {
    warnings?: string[];
    warning_count?: number;
    width_mm?: string;
    height_mm?: string;
    bleed_mm?: string;
    dpi?: number;
    include_back?: boolean;
    card_count?: number;
  };
  has_print_pdf?: boolean;
  student_count: number;
  created_at: string;
  updated_at: string;
};

export type IdCardRequestRow = {
  id: string;
  student: string | null;
  photo_url: string | null;
  changed_since: boolean;
  details: {
    name: string;
    card_number?: string;
    father_name?: string;
    mother_name?: string;
    father_mobile?: string;
    mother_mobile?: string;
    designation?: string;
    employee_id?: string;
    joining_date?: string;
    qualification?: string;
    husband_name?: string;
    remark?: string;
    gr_number: string;
    class_name: string;
    section: string;
    gender: string;
    date_of_birth: string;
    blood_group: string;
    father_or_guardian_name: string;
    phone: string;
    address: string;
    has_photo: boolean;
  };
};

export type IdCardRequestDetail = IdCardRequest & {
  students: IdCardRequestRow[];
  status_events?: RequestStatusEvent[];
  notifications?: RequestNotificationEvent[];
  print_versions?: PrintVersion[];
};

export type Page<T> = { results: T[]; next?: string | null; count?: number };

/** What the teacher and the ID office read for each status. */
export const REQUEST_STATUS_TEXT: Record<RequestStatus, string> = {
  NEW: 'Received',
  PRINTING: 'Printing',
  DELIVERED: 'Delivered',
  CANCELLED: 'Cancelled',
};

export const idCardRequests = {
  list: (p: Record<string, string> = {}) =>
    api<Page<IdCardRequest>>(`/id-card-requests/?${new URLSearchParams(p)}`),
  page: (path: string) => api<Page<IdCardRequest>>(path),
  get: (id: string) => api<IdCardRequestDetail>(`/id-card-requests/${id}/`),
  send: (studentIds: string[], note: string) =>
    api<IdCardRequestDetail>('/id-card-requests/', {
      method: 'POST',
      body: JSON.stringify({ student_ids: studentIds, note }),
    }),
  setStatus: (id: string, status: RequestStatus, officeNote?: string) =>
    api<IdCardRequestDetail>(`/id-card-requests/${id}/status/`, {
      method: 'POST',
      body: JSON.stringify(officeNote === undefined ? { status } : { status, office_note: officeNote }),
    }),
  generatePdf: (id: string, opts: { templateId?: string; reason?: string } = {}) =>
    api<IdCardRequestDetail>(`/id-card-requests/${id}/generate-pdf/`, {
      method: 'POST',
      body: JSON.stringify({
        ...(opts.templateId ? { template_id: opts.templateId } : {}),
        ...(opts.reason ? { reason: opts.reason } : {}),
      }),
    }),
  downloadPdf: (req: IdCardRequest, version = req.print_version || 1) =>
    download(`/id-card-requests/${req.id}/pdf/?version=${version}`, `${req.request_number}-v${version}.pdf`),
  previewPath: (id: string, version: number, page: number) =>
    `/id-card-requests/${id}/preview/?version=${version}&page=${page}`,
  printClasses: (school = '') =>
    api<{ results: PrintClass[] }>(`/id-card-requests/print-classes/${school ? `?school=${school}` : ''}`),
  retryNotification: (requestId: string, eventId: string, force = false) =>
    api<RequestNotificationEvent>(`/id-card-requests/${requestId}/notifications/${eventId}/retry/`, {
      method: 'POST',
      body: JSON.stringify({ force }),
    }),
  downloadCsv: (req: IdCardRequest) => download(`/id-card-requests/${req.id}/csv/`, `${req.request_number}.csv`),
};

/** The PDF is still being made on the server. */
export function isPrintBusy(status?: PrintStatus) {
  return status === 'INTAKE' || status === 'PENDING' || status === 'GENERATING';
}

export function shortDate(iso: string) {
  return new Date(iso).toLocaleDateString('en-IN', { day: 'numeric', month: 'short', year: 'numeric' });
}

export function cardCount(n: number) {
  return `${n} ID ${n === 1 ? 'card' : 'cards'}`;
}
