import { api, download } from '../../api';

export type IdCardStatus = 'SENT' | 'NOT_SENT';
export type RequestStatus = 'NEW' | 'PRINTING' | 'DELIVERED' | 'CANCELLED';

export type IdCardRequest = {
  id: string;
  request_number: string;
  school: string;
  school_name: string;
  school_code?: string;
  branch: string | null;
  branch_name: string | null;
  city_name: string | null;
  sent_by_name: string;
  note: string;
  status: RequestStatus;
  status_label: string;
  office_note: string;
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

export type IdCardRequestDetail = IdCardRequest & { students: IdCardRequestRow[] };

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
  downloadCsv: (req: IdCardRequest) => download(`/id-card-requests/${req.id}/csv/`, `${req.request_number}.csv`),
};

export function shortDate(iso: string) {
  return new Date(iso).toLocaleDateString('en-IN', { day: 'numeric', month: 'short', year: 'numeric' });
}

export function cardCount(n: number) {
  return `${n} ID ${n === 1 ? 'card' : 'cards'}`;
}
