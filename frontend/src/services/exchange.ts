import { api } from '../api';

export interface ExchangeCandidateSize {
  size: string;
  available_qty: number;
  active: boolean;
  recommended: boolean;
  stock_status: 'IN_STOCK' | 'LOW_STOCK' | 'OUT_OF_STOCK';
}

export interface ExchangeOrderItem {
  id: string;
  garment_name: string;
  product_id: string;
  current_holdings: Record<string, number>;
  exchangeable_units: number;
  candidate_sizes: ExchangeCandidateSize[];
  is_delivered: boolean;
  not_delivered_reason: string;
  has_active_exchange: boolean;
  active_exchange_id: string | null;
}

export interface SizeExchangeRequestItem {
  id: string;
  order: string;
  order_number: string;
  order_item: string;
  garment_name: string;
  from_size: string;
  to_size: string;
  quantity: number;
  reason: 'TOO_SMALL' | 'TOO_BIG' | 'NOT_SIZE';
  parent_note: string;
  status:
    | 'SUBMITTED'
    | 'UNDER_REVIEW'
    | 'APPROVED'
    | 'AWAITING_RETURN'
    | 'WINDOW_CONFIRMED'
    | 'HANDOVER_SCHEDULED'
    | 'RECEIVED'
    | 'COMPLETED'
    | 'REJECTED'
    | 'WITHDRAWN'
    | 'CANCELLED';
  review_reason: string;
  review_note: string;
  inspection_result: 'PENDING' | 'RESTOCKABLE' | 'DAMAGED';
  reservation_state: 'NONE' | 'RESERVED' | 'LOCKED' | 'CONSUMED' | 'RELEASED';
  window_mode: 'NONE' | 'DATE_RANGE' | 'EVENT';
  window_start: string | null;
  window_end: string | null;
  reversal_window_end: string | null;
  created_at: string;
  updated_at: string;
  created_by_name: string;
  student_name?: string;
  school_name?: string;
  city_name?: string;
  can_withdraw: boolean;
  can_approve: boolean;
  can_confirm_window: boolean;
  can_set_handover: boolean;
  can_receive: boolean;
  can_complete: boolean;
  can_reject: boolean;
  can_return_original: boolean;
  can_reverse_receipt: boolean;
}

export interface OrderExchangeSummary {
  order_id: string;
  order_number: string;
  order_status: string;
  delivered_at: string | null;
  window_starts_at: string | null;
  window_ends_at: string | null;
  within_window: boolean;
  window_reason: string;
  delivered_event_exists: boolean;
  items: ExchangeOrderItem[];
  requests: SizeExchangeRequestItem[];
}

export interface ExchangeQueueResponse {
  count: number;
  results: SizeExchangeRequestItem[];
}

export interface ExchangeCreatePayload {
  order_item_id: string;
  from_size: string;
  to_size: string;
  quantity: number;
  reason: 'TOO_SMALL' | 'TOO_BIG' | 'NOT_SIZE';
  parent_note?: string;
}

export interface StaffActionPayload {
  action:
    | 'APPROVE'
    | 'CONFIRM_WINDOW'
    | 'SET_HANDOVER'
    | 'RECEIVE'
    | 'COMPLETE'
    | 'REJECT'
    | 'RETURN_ORIGINAL'
    | 'REVERSE_RECEIPT';
  note?: string;
  inspection_result?: 'RESTOCKABLE' | 'DAMAGED';
  window_mode?: 'NONE' | 'DATE_RANGE' | 'EVENT';
  window_start?: string;
  window_end?: string;
}

function normalizeRequest(raw: Record<string, any>): SizeExchangeRequestItem {
  if ('garment_name' in raw && 'can_approve' in raw) {
    return raw as SizeExchangeRequestItem;
  }
  const rawStatus = String(raw.status || 'REQUESTED');
  const reviewReasons: string[] = Array.isArray(raw.review_reasons) ? raw.review_reasons : [];
  const statusMap: Record<string, SizeExchangeRequestItem['status']> = {
    REQUESTED: reviewReasons.length ? 'UNDER_REVIEW' : 'SUBMITTED',
    APPROVED: 'APPROVED',
    RECEIVED: 'RECEIVED',
    COMPLETED: 'COMPLETED',
    INSPECTION_FAILED: 'REJECTED',
    REJECTED: 'REJECTED',
    WITHDRAWN: 'WITHDRAWN',
  };
  const resMap: Record<string, SizeExchangeRequestItem['reservation_state']> = {
    HELD: 'RESERVED',
    LOCKED: 'LOCKED',
    CONSUMED: 'CONSUMED',
    RELEASED: 'RELEASED',
  };
  const condMap: Record<string, SizeExchangeRequestItem['inspection_result']> = {
    UNCHECKED: 'PENDING',
    RESTOCKABLE: 'RESTOCKABLE',
    NOT_RESTOCKABLE: 'DAMAGED',
  };
  const isRequested = rawStatus === 'REQUESTED';
  const isApproved = rawStatus === 'APPROVED';
  const isReceived = rawStatus === 'RECEIVED';
  const isFailed = rawStatus === 'INSPECTION_FAILED';

  return {
    id: String(raw.id),
    order: String(raw.order || ''),
    order_number: String(raw.order_number || ''),
    order_item: String(raw.order_item || ''),
    garment_name: String(raw.product_name || raw.garment_name || ''),
    from_size: String(raw.from_size || ''),
    to_size: String(raw.target_size || raw.to_size || ''),
    quantity: Number(raw.quantity || 1),
    reason: (raw.reason || 'TOO_SMALL') as SizeExchangeRequestItem['reason'],
    parent_note: String(raw.next_action || ''),
    status: statusMap[rawStatus] || 'SUBMITTED',
    review_reason: reviewReasons.join(', '),
    review_note: String(raw.handover_note || raw.condition_note || raw.rejection_reason || ''),
    inspection_result: condMap[String(raw.condition || 'UNCHECKED')] || 'PENDING',
    reservation_state: resMap[String(raw.reservation || 'HELD')] || 'NONE',
    window_mode: 'NONE',
    window_start: raw.window_starts_at || null,
    window_end: raw.window_ends_at || null,
    reversal_window_end: null,
    created_at: String(raw.created_at || ''),
    updated_at: String(raw.updated_at || ''),
    created_by_name: '',
    can_withdraw: isRequested || isApproved,
    can_confirm_window: isRequested && reviewReasons.includes('NO_DELIVERY_RECORD'),
    can_set_handover: isRequested && reviewReasons.includes('HOME_SWAP'),
    can_approve: isRequested && !reviewReasons.includes('NO_DELIVERY_RECORD') && !reviewReasons.includes('HOME_SWAP'),
    can_receive: isApproved,
    can_complete: isReceived,
    can_reject: isRequested || isApproved,
    can_return_original: isFailed,
    can_reverse_receipt: isReceived,
  };
}

function normalizeSummary(raw: Record<string, any>): OrderExchangeSummary {
  const rawItems: Record<string, any>[] = Array.isArray(raw.items) ? raw.items : [];
  const items: ExchangeOrderItem[] = rawItems.map((it) => {
    if ('current_holdings' in it && 'candidate_sizes' in it) {
      return it as ExchangeOrderItem;
    }
    const holdings: Record<string, number> = it.holdings || {};
    const exMap: Record<string, number> =
      typeof it.exchangeable_units === 'object' && it.exchangeable_units !== null
        ? it.exchangeable_units
        : {};
    const totalExchangeable =
      typeof it.exchangeable_units === 'number'
        ? it.exchangeable_units
        : Object.values(exMap).reduce((sum, n) => sum + Number(n || 0), 0);
    const availSizes: Record<string, any>[] = Array.isArray(it.available_sizes) ? it.available_sizes : [];
    const candidate_sizes: ExchangeCandidateSize[] = availSizes.map((s) => ({
      size: String(s.size),
      available_qty: s.available ? 1 : 0,
      active: Boolean(s.active),
      recommended: false,
      stock_status: (s.availability || (s.available ? 'IN_STOCK' : 'OUT_OF_STOCK')) as ExchangeCandidateSize['stock_status'],
    }));
    return {
      id: String(it.order_item_id || it.id),
      garment_name: String(it.product_name || it.garment_name || ''),
      product_id: String(it.product_id || ''),
      current_holdings: holdings,
      exchangeable_units: it.eligible ? totalExchangeable : 0,
      candidate_sizes,
      is_delivered: raw.order_status === 'DELIVERED',
      not_delivered_reason: String(it.ineligibility_reason || ''),
      has_active_exchange: Boolean(it.active_request),
      active_exchange_id: it.active_request?.id ? String(it.active_request.id) : null,
    };
  });

  const rawReqs: Record<string, any>[] = Array.isArray(raw.requests) ? raw.requests : [];
  return {
    order_id: String(raw.order_id || ''),
    order_number: String(raw.order_number || ''),
    order_status: String(raw.order_status || ''),
    delivered_at: raw.delivered_at || null,
    window_starts_at: raw.window_starts_at || null,
    window_ends_at: raw.window_ends_at || null,
    within_window: Boolean(raw.within_window),
    window_reason: String(raw.window_reason || ''),
    delivered_event_exists: Boolean(raw.delivered_event_exists),
    items,
    requests: rawReqs.map(normalizeRequest),
  };
}

export const exchangeService = {
  async getOrderSummary(orderId: string): Promise<OrderExchangeSummary> {
    const raw = await api<Record<string, any>>(`/orders/${orderId}/exchange/`);
    return normalizeSummary(raw);
  },

  async submitRequest(orderId: string, payload: ExchangeCreatePayload): Promise<SizeExchangeRequestItem> {
    const idempotencyKey =
      typeof crypto !== 'undefined' && crypto.randomUUID
        ? crypto.randomUUID()
        : `ex-${Date.now()}-${Math.random().toString(36).slice(2)}`;
    const raw = await api<Record<string, any>>(`/orders/${orderId}/exchange/`, {
      method: 'POST',
      headers: { 'Idempotency-Key': idempotencyKey },
      body: JSON.stringify({
        order_item: payload.order_item_id,
        from_size: payload.from_size,
        target_size: payload.to_size,
        quantity: payload.quantity,
        reason: payload.reason,
      }),
    });
    return normalizeRequest(raw);
  },

  async withdrawRequest(orderId: string, requestId: string): Promise<SizeExchangeRequestItem> {
    const raw = await api<Record<string, any>>(`/orders/${orderId}/exchange/${requestId}/withdraw/`, {
      method: 'POST',
    });
    return normalizeRequest(raw);
  },

  async listQueue(params?: {
    status?: string;
    search?: string;
    school?: string;
    city?: string;
  }): Promise<ExchangeQueueResponse> {
    const q = new URLSearchParams();
    if (params?.status) {
      const mapped =
        params.status === 'UNDER_REVIEW' || params.status === 'SUBMITTED'
          ? 'REQUESTED'
          : params.status;
      q.set('status', mapped);
    }
    const queryString = q.toString();
    const raw = await api<{ count?: number; results?: Record<string, any>[] }>(
      `/orders/exchange-queue/${queryString ? `?${queryString}` : ''}`
    );
    const results = (raw.results || []).map(normalizeRequest);
    return { count: raw.count ?? results.length, results };
  },

  async executeAction(requestId: string, payload: StaffActionPayload): Promise<SizeExchangeRequestItem> {
    const slug = payload.action.toLowerCase().replace(/_/g, '-');
    const body: Record<string, unknown> = { note: payload.note || '' };
    if (payload.action === 'SET_HANDOVER' || payload.action === 'APPROVE') {
      body.handover_method = 'SCHOOL_COUNTER';
    } else if (payload.action === 'RECEIVE') {
      body.condition = payload.inspection_result === 'DAMAGED' ? 'NOT_RESTOCKABLE' : 'RESTOCKABLE';
      body.replacement_set_aside = true;
      body.condition_note = payload.note || '';
    } else if (payload.action === 'COMPLETE') {
      body.handover_evidence = 'COUNTER_HANDOVER';
      body.received_by_name = 'Pilot Parent';
    } else if (payload.action === 'CONFIRM_WINDOW') {
      body.window_confirmed_start = payload.window_start || new Date().toISOString().slice(0, 10);
    }
    const raw = await api<Record<string, any>>(`/orders/exchange-queue/${requestId}/${slug}/`, {
      method: 'POST',
      body: JSON.stringify(body),
    });
    return normalizeRequest(raw);
  },
};
