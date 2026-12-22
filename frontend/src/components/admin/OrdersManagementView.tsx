import { useEffect, useMemo, useRef, useState } from 'react';
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { allPages, cityAdmin, money, portalApi, relative } from '../../api';
import { PaymentsToCheck } from '../PaymentsToCheck';
import { ArrowRight, X } from '../ui/icons';
import { TailorSheetButton, TailorSheetCard } from './TailorSheetCard';
import { ListSkeleton } from './charts';
import './panel.css';

export interface OrdersManagementViewProps {
  scope?: 'all' | 'city';
  eyebrow?: string;
  title?: string;
  subtitle?: string;
  showCityFilter?: boolean;
}

/**
 * Unified Orders Management view used by Boss Panel (all cities & schools),
 * Admin Portal (all orders in the user's scope), and State Admin Panel.
 *
 * Uses GET /api/orders/ with cursor pagination, filters, bulk status updates,
 * order detail modal, tailor sheet export, payments to check, and 30s polling.
 */
export function OrdersManagementView({
  scope = 'all',
  eyebrow,
  title,
  subtitle,
  showCityFilter,
}: OrdersManagementViewProps) {
  const isAll = scope === 'all';
  const cityFilterEnabled = showCityFilter ?? isAll;

  const [showPayments, setShowPayments] = useState(false);
  const queryClient = useQueryClient();
  const [selectedCity, setSelectedCity] = useState<string>('');
  const [selectedSchool, setSelectedSchool] = useState<string>('');
  const [selectedStatus, setSelectedStatus] = useState<string>('');
  const [dateFrom, setDateFrom] = useState<string>('');
  const [dateTo, setDateTo] = useState<string>('');

  // Selected orders for bulk action
  const [selectedOrderIds, setSelectedOrderIds] = useState<Set<string>>(new Set());
  const [bulkStatusModal, setBulkStatusModal] = useState<boolean>(false);
  const [activeOrderDetailId, setActiveOrderDetailId] = useState<string | null>(null);

  // Cities list for filter dropdown (only when city filter is enabled)
  const { data: citiesData } = useQuery({
    queryKey: ['orders-cities-list'],
    queryFn: () => portalApi.cities(),
    enabled: cityFilterEnabled,
  });
  const cities = citiesData?.results ?? [];

  // Schools list for filter dropdown
  const { data: schoolsData } = useQuery({
    queryKey: ['orders-schools-list'],
    queryFn: () => allPages(cityAdmin.schools, { page_size: '200' }),
  });
  const allSchools = schoolsData?.results ?? [];
  const schools = useMemo(() => {
    if (!selectedCity) return allSchools;
    return allSchools.filter((s) => s.city === selectedCity);
  }, [allSchools, selectedCity]);

  // Track latest update timestamp for 30s polling
  const lastUpdatedRef = useRef<string>(new Date().toISOString());
  const queryKey = useMemo(
    () => ['orders-management', scope, selectedCity, selectedSchool, selectedStatus, dateFrom, dateTo],
    [scope, selectedCity, selectedSchool, selectedStatus, dateFrom, dateTo],
  );

  // Cursor paginated orders
  const {
    data,
    fetchNextPage,
    hasNextPage,
    isFetchingNextPage,
    isLoading,
    isError,
    refetch,
  } = useInfiniteQuery({
    queryKey,
    queryFn: ({ pageParam }) => {
      const p: Record<string, string> = {};
      if (pageParam) {
        const url = new URL(pageParam, window.location.origin);
        for (const [k, v] of url.searchParams.entries()) p[k] = v;
      }
      if (selectedCity) p.city = selectedCity;
      if (selectedSchool) p.school = selectedSchool;
      if (selectedStatus) p.status = selectedStatus;
      if (dateFrom) p.date_from = dateFrom;
      if (dateTo) p.date_to = dateTo;
      return cityAdmin.orders(p);
    },
    getNextPageParam: (last) => relative(last.next),
    initialPageParam: null as string | null,
  });

  const orders = useMemo(() => data?.pages.flatMap((p) => p.results) ?? [], [data]);

  // Poll every 30s with updated_since timestamp to fetch only changed rows
  useEffect(() => {
    const timer = setInterval(async () => {
      try {
        const params: Record<string, string> = { updated_since: lastUpdatedRef.current };
        if (selectedCity) params.city = selectedCity;
        const changed = await cityAdmin.orders(params);
        lastUpdatedRef.current = new Date().toISOString();
        if (changed.results && changed.results.length > 0) {
          queryClient.invalidateQueries({ queryKey: ['orders-management'] });
        }
      } catch {
        // Silent poll error handling
      }
    }, 30000);
    return () => clearInterval(timer);
  }, [queryClient, selectedCity]);

  const toggleSelectOrder = (id: string) => {
    setSelectedOrderIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const selectAllVisible = () => {
    if (selectedOrderIds.size === orders.length) {
      setSelectedOrderIds(new Set());
    } else {
      setSelectedOrderIds(new Set(orders.map((o) => o.id)));
    }
  };

  const hasActiveFilters = Boolean(selectedCity || selectedSchool || selectedStatus || dateFrom || dateTo);
  const colCount = cityFilterEnabled ? 9 : 8;

  return (
    <div>
      <PaymentsToCheck
        school={selectedSchool || undefined}
        open={showPayments}
        onToggle={() => setShowPayments((value) => !value)}
      />
      {!showPayments && (
        <>
          <div className="page-head">
            <div>
              <div className="eyebrow">{eyebrow ?? 'ORDERS & FULFILLMENT'}</div>
              <h1>{title ?? (isAll ? 'All Orders' : 'State Orders')}</h1>
              <p className="muted">
                {subtitle ??
                  (isAll
                    ? 'Every order received across schools and cities. Auto-refreshes changes every 30 seconds.'
                    : "Filtered by city's schools, status, date. Auto-refreshes changes every 30 seconds.")}
              </p>
            </div>
            <div style={{ display: 'flex', gap: '8px', alignItems: 'center' }}>
              {selectedOrderIds.size > 0 && (
                <button
                  type="button"
                  className="primary"
                  style={{ width: 'auto' }}
                  onClick={() => setBulkStatusModal(true)}
                >
                  Bulk Status Update ({selectedOrderIds.size})
                </button>
              )}
              <button type="button" className="secondary" style={{ width: 'auto' }} onClick={() => void refetch()}>
                Refresh
              </button>
            </div>
          </div>

          <TailorSheetCard schools={schools} />

          <div className="card">
            {/* Filters */}
            <div className="filters">
              {cityFilterEnabled && (
                <label>
                  <span>City:</span>
                  <select
                    value={selectedCity}
                    onChange={(e) => {
                      setSelectedCity(e.target.value);
                      setSelectedSchool('');
                    }}
                  >
                    <option value="">All Cities</option>
                    {cities.map((c) => (
                      <option key={c.id} value={c.id}>
                        {c.name} ({c.code})
                      </option>
                    ))}
                  </select>
                </label>
              )}

              <label>
                <span>School:</span>
                <select value={selectedSchool} onChange={(e) => setSelectedSchool(e.target.value)}>
                  <option value="">{isAll ? 'All Schools' : 'All Schools in State'}</option>
                  {schools.map((s) => (
                    <option key={s.id} value={s.id}>
                      {s.name} ({s.code})
                    </option>
                  ))}
                </select>
              </label>

              <label>
                <span>Status:</span>
                <select value={selectedStatus} onChange={(e) => setSelectedStatus(e.target.value)}>
                  <option value="">All Statuses</option>
                  <option value="PLACED">Placed</option>
                  <option value="CONFIRMED">Confirmed</option>
                  <option value="PROCESSING">Processing</option>
                  <option value="PACKED">Packed</option>
                  <option value="DISPATCHED">Dispatched</option>
                  <option value="DELIVERED">Delivered</option>
                  <option value="CANCELLED">Cancelled</option>
                  <option value="RETURNED">Returned</option>
                </select>
              </label>

              <label>
                <span>From Date:</span>
                <input type="date" value={dateFrom} onChange={(e) => setDateFrom(e.target.value)} />
              </label>

              <label>
                <span>To Date:</span>
                <input type="date" value={dateTo} onChange={(e) => setDateTo(e.target.value)} />
              </label>

              {hasActiveFilters && (
                <button
                  type="button"
                  className="link-button"
                  style={{ alignSelf: 'center', marginTop: '14px' }}
                  onClick={() => {
                    setSelectedCity('');
                    setSelectedSchool('');
                    setSelectedStatus('');
                    setDateFrom('');
                    setDateTo('');
                  }}
                >
                  Clear Filters
                </button>
              )}
            </div>

            {isError && (
              <div className="pad error">
                Could not load orders. <button type="button" className="link-button" onClick={() => void refetch()}>Try again</button>
              </div>
            )}

            {/* Orders Table */}
            {isLoading ? (
              <ListSkeleton rows={6} />
            ) : (
              <div className="table-scroll">
                <table className="data">
                  <thead>
                    <tr>
                      <th style={{ width: '30px' }}>
                        <input
                          type="checkbox"
                          aria-label="Select all visible orders"
                          checked={orders.length > 0 && selectedOrderIds.size === orders.length}
                          onChange={selectAllVisible}
                        />
                      </th>
                      <th>Order Number</th>
                      <th>Student &amp; School</th>
                      {cityFilterEnabled && <th>City</th>}
                      <th>Date</th>
                      <th>Status</th>
                      <th>Payment</th>
                      <th className="r">Total</th>
                      <th className="r">Action</th>
                    </tr>
                  </thead>
                  <tbody>
                    {orders.length === 0 ? (
                      <tr>
                        <td colSpan={colCount} className="muted" style={{ textAlign: 'center', padding: '32px' }}>
                          No orders match your filter criteria.
                        </td>
                      </tr>
                    ) : (
                      orders.map((o) => {
                        const isChecked = selectedOrderIds.has(o.id);
                        return (
                          <tr key={o.id} style={{ background: isChecked ? '#edf6ef' : 'transparent' }}>
                            <td>
                              <input
                                type="checkbox"
                                aria-label={`Select order ${o.order_number}`}
                                checked={isChecked}
                                onChange={() => toggleSelectOrder(o.id)}
                              />
                            </td>
                            <td>
                              <button
                                type="button"
                                className="cell-link mono"
                                style={{ background: 'none', border: 0, padding: 0, cursor: 'pointer', font: 'inherit' }}
                                onClick={() => setActiveOrderDetailId(o.id)}
                              >
                                {o.order_number}
                              </button>
                            </td>
                            <td>
                              <b>{o.student_name}</b>
                              <small className="gr">
                                {o.school_name} ({o.school_code})
                              </small>
                            </td>
                            {cityFilterEnabled && <td>{o.city_name || '-'}</td>}
                            <td className="mono" style={{ fontSize: '12px' }}>
                              {new Date(o.created_at).toLocaleString('en-IN', { dateStyle: 'short', timeStyle: 'short' })}
                            </td>
                            <td>
                              <span className={`badge s-${o.status.toLowerCase()}`}>{o.status}</span>
                            </td>
                            <td>
                              <span className={`badge s-${o.payment_status.toLowerCase()}`}>
                                {o.payment_view?.state ? o.payment_view.state.replace(/_/g, ' ') : o.payment_status}
                              </span>
                              <small className="gr">{o.payment_method}</small>
                            </td>
                            <td className="r mono">
                              <b>{money(o.total)}</b>
                            </td>
                            <td className="r actions">
                              <button
                                type="button"
                                className="link-button"
                                onClick={() => setActiveOrderDetailId(o.id)}
                              >
                                View Detail <ArrowRight width={13} height={13} aria-hidden="true" />
                              </button>
                            </td>
                          </tr>
                        );
                      })
                    )}
                  </tbody>
                </table>
              </div>
            )}

            {hasNextPage && (
              <div className="load-more">
                <button
                  type="button"
                  className="secondary"
                  disabled={isFetchingNextPage}
                  onClick={() => void fetchNextPage()}
                >
                  {isFetchingNextPage ? 'Loading more...' : 'Load more orders'}
                </button>
              </div>
            )}
          </div>

          {/* Bulk Status Update Modal */}
          {bulkStatusModal && (
            <BulkStatusUpdateModal
              orderIds={Array.from(selectedOrderIds)}
              onClose={() => setBulkStatusModal(false)}
              onSuccess={() => {
                setBulkStatusModal(false);
                setSelectedOrderIds(new Set());
                void refetch();
              }}
            />
          )}

          {/* Order Detail Modal */}
          {activeOrderDetailId && (
            <OrderDetailModal
              orderId={activeOrderDetailId}
              onClose={() => setActiveOrderDetailId(null)}
              onUpdated={() => {
                void refetch();
              }}
            />
          )}
        </>
      )}
    </div>
  );
}

function BulkStatusUpdateModal({
  orderIds,
  onClose,
  onSuccess,
}: {
  orderIds: string[];
  onClose: () => void;
  onSuccess: () => void;
}) {
  const [newStatus, setNewStatus] = useState<string>('DISPATCHED');
  const [note, setNote] = useState<string>('Dispatched from fulfillment center');
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const mutation = useMutation({
    mutationFn: () => cityAdmin.bulkStatus(orderIds, newStatus, note),
    onSuccess: () => onSuccess(),
    onError: (err: any) => setErrorMsg(err.message || 'Bulk update failed.'),
  });

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal" onClick={(e) => e.stopPropagation()}>
        <div className="card-head">
          <h2>Bulk Status Update ({orderIds.length} Orders)</h2>
          <button type="button" className="icon-btn" onClick={onClose} aria-label="Close">
            <X width={18} height={18} />
          </button>
        </div>
        <form
          onSubmit={(e) => {
            e.preventDefault();
            mutation.mutate();
          }}
          className="form-card"
          style={{ padding: '20px' }}
        >
          <p className="muted" style={{ margin: 0, fontSize: '13px' }}>
            Updates {orderIds.length} orders in a single bulk UPDATE query and generates status history events.
          </p>

          {errorMsg && <div className="error">{errorMsg}</div>}

          <label>
            <span>Target Status:</span>
            <select value={newStatus} onChange={(e) => setNewStatus(e.target.value)}>
              <option value="PROCESSING">Processing</option>
              <option value="PACKED">Packed</option>
              <option value="DISPATCHED">Dispatched</option>
              <option value="DELIVERED">Delivered</option>
              <option value="CANCELLED">Cancelled</option>
            </select>
          </label>

          <label>
            <span>Status Event Note:</span>
            <input
              type="text"
              value={note}
              onChange={(e) => setNote(e.target.value)}
              placeholder="e.g. Courier dispatch docket assigned"
            />
          </label>

          <div className="modal-actions" style={{ marginTop: '16px' }}>
            <button type="button" className="secondary" onClick={onClose}>
              Cancel
            </button>
            <button type="submit" className="primary" disabled={mutation.isPending}>
              {mutation.isPending ? 'Updating...' : `Update ${orderIds.length} Orders`}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}

function OrderDetailModal({
  orderId,
  onClose,
  onUpdated,
}: {
  orderId: string;
  onClose: () => void;
  onUpdated: () => void;
}) {
  const { data: order, isLoading, refetch } = useQuery({
    queryKey: ['order-detail', orderId],
    queryFn: () => cityAdmin.orderDetail(orderId),
  });

  const nextStatusMap: Record<string, string> = {
    PLACED: 'CONFIRMED',
    CONFIRMED: 'PROCESSING',
    PROCESSING: 'PACKED',
    PACKED: 'DISPATCHED',
    DISPATCHED: 'DELIVERED',
  };

  const advanceMutation = useMutation({
    mutationFn: (nextSt: string) => cityAdmin.updateOrderStatus(orderId, nextSt),
    onSuccess: () => {
      void refetch();
      onUpdated();
    },
  });

  if (isLoading || !order) {
    return (
      <div className="modal-backdrop" onClick={onClose}>
        <div className="modal pad">
          <p>Loading order details...</p>
        </div>
      </div>
    );
  }

  const nextStatus = nextStatusMap[order.status];

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal" style={{ width: 'min(720px, 100%)' }} onClick={(e) => e.stopPropagation()}>
        <div className="card-head">
          <div>
            <h2>Order {order.order_number}</h2>
            <div className="muted" style={{ fontSize: '12px' }}>
              {order.school_name}
              {order.city_name ? `, ${order.city_name}` : ''} | Student: {order.student_name} ({order.student_gr})
            </div>
          </div>
          <button type="button" className="icon-btn" onClick={onClose} aria-label="Close">
            <X width={18} height={18} />
          </button>
        </div>

        <div className="pad-tight" style={{ paddingTop: '16px' }}>
          {/* Header highlights */}
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '16px', flexWrap: 'wrap', gap: '8px' }}>
            <div style={{ display: 'flex', gap: '8px', alignItems: 'center', flexWrap: 'wrap' }}>
              <span className={`badge s-${order.status.toLowerCase()}`}>{order.status}</span>
              <span className={`badge s-${order.payment_status.toLowerCase()}`}>{order.payment_status}</span>
              <span className="mono" style={{ fontSize: '13px' }}>
                Total: <b>{money(order.total)}</b>
              </span>
            </div>

            <div style={{ display: 'flex', gap: '8px', alignItems: 'center', flexWrap: 'wrap' }}>
              <TailorSheetButton orderId={order.id} />
              {nextStatus && (
                <button
                  type="button"
                  className="primary"
                  style={{ width: 'auto' }}
                  disabled={advanceMutation.isPending}
                  onClick={() => advanceMutation.mutate(nextStatus)}
                >
                  {advanceMutation.isPending ? 'Updating...' : `Mark as ${nextStatus}`}
                </button>
              )}
            </div>
          </div>

          {/* Items Table */}
          <h3>Order Items</h3>
          <table className="data" style={{ marginBottom: '20px' }}>
            <thead>
              <tr>
                <th>Product &amp; Size</th>
                <th>SKU</th>
                <th className="r">Quantity</th>
                <th className="r">Unit Price</th>
              </tr>
            </thead>
            <tbody>
              {order.items.map((it) => {
                const cdisplay = it.customisation_display || {};
                const hasCustom =
                  Object.keys(cdisplay).length > 0 ||
                  (it.customisation_data && Object.keys(it.customisation_data).length > 0);
                return (
                  <tr key={it.id}>
                    <td>
                      <b>{it.product_name}</b>
                      <small className="muted">Size: {it.variant_size || 'Standard'}</small>
                      {it.measurement && (
                        <small className="muted">
                          Measured: {it.measurement.height_cm} cm, {it.measurement.weight_kg} kg
                          {it.measurement.shoulder_cm !== null ? `, shoulders ${it.measurement.shoulder_cm} cm` : ''}
                          {it.measurement.source
                            ? ` (${it.measurement.source === 'CAMERA' ? 'camera' : 'typed'}${it.measurement.shoulder_edited ? ', shoulder changed' : ''})`
                            : ''}
                        </small>
                      )}
                      {hasCustom && (
                        <div style={{ marginTop: '8px', padding: '8px 10px', background: '#f5f9f6', border: '1px solid #d4ded6', borderRadius: '6px' }}>
                          <span style={{ fontSize: '11px', fontWeight: 700, color: '#2a6a4e', display: 'block', marginBottom: '4px' }}>
                            CUSTOMISATION DETAILS
                          </span>
                          {Object.keys(cdisplay).length > 0
                            ? Object.entries(cdisplay).map(([key, item]: [string, any]) => (
                                <div key={key} style={{ fontSize: '12px', margin: '4px 0', display: 'flex', alignItems: 'center', gap: '8px' }}>
                                  <span className="muted" style={{ textTransform: 'capitalize' }}>
                                    {key.replace(/_/g, ' ')}:
                                  </span>
                                  {item.type === 'image' ? (
                                    <div style={{ display: 'inline-flex', alignItems: 'center', gap: '8px' }}>
                                      {item.url ? (
                                        <img
                                          src={item.url}
                                          alt="Customisation"
                                          style={{ width: '40px', height: '40px', objectFit: 'cover', borderRadius: '4px', border: '1px solid #ccc' }}
                                        />
                                      ) : null}
                                      <div style={{ display: 'flex', flexDirection: 'column', gap: '2px' }}>
                                        {item.full_url && (
                                          <a href={item.full_url} target="_blank" rel="noopener noreferrer" style={{ fontSize: '11px', color: '#2a6a4e', fontWeight: 600 }}>
                                            View Print-Ready (300 DPI)
                                          </a>
                                        )}
                                        <small className="mono muted" style={{ fontSize: '10px' }}>
                                          Key: {item.file_key} ({item.status})
                                        </small>
                                      </div>
                                    </div>
                                  ) : (
                                    <b>{String(item.value ?? '')}</b>
                                  )}
                                </div>
                              ))
                            : Object.entries(it.customisation_data).map(([k, v]) => (
                                <div key={k} style={{ fontSize: '12px' }}>
                                  <span className="muted">{k}:</span> <b>{String(v)}</b>
                                </div>
                              ))}
                        </div>
                      )}
                    </td>
                    <td className="mono">{it.variant_sku}</td>
                    <td className="r mono">{it.quantity}</td>
                    <td className="r mono">{money(it.unit_price_snapshot)}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>

          {/* Status Timeline */}
          <h3>Status Timeline</h3>
          <div style={{ display: 'flex', flexDirection: 'column', gap: '8px', marginBottom: '20px' }}>
            {order.status_events.length === 0 ? (
              <p className="muted" style={{ fontSize: '13px' }}>
                No events recorded.
              </p>
            ) : (
              order.status_events.map((ev) => (
                <div
                  key={ev.id}
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    gap: '12px',
                    padding: '8px 12px',
                    background: '#fafbf8',
                    border: '1px solid var(--line)',
                    borderRadius: '4px',
                    fontSize: '13px',
                  }}
                >
                  <span className={`badge s-${ev.status.toLowerCase()}`}>{ev.status}</span>
                  <span style={{ flex: 1 }}>{ev.note || 'Status updated'}</span>
                  <span className="mono muted" style={{ fontSize: '11px' }}>
                    {new Date(ev.timestamp).toLocaleString('en-IN', { dateStyle: 'short', timeStyle: 'short' })}
                  </span>
                </div>
              ))
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
