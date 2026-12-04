import { PaymentReturnNotice } from '../components/PaymentReturnNotice';
import { useEffect, useMemo, useRef, useState } from 'react';
import { Check } from '../components/ui/icons';
import { Link, Route, Routes, useLocation } from 'react-router-dom';
import { Shell } from '../App';
import { ListenButton } from '../components/ListenButton';
import { SelectionFlow } from '../components/SelectionFlow';
import { Cart, Timeline, type CartItem } from '../components/Store';
import { FitFeedbackPrompt } from '../components/orders/FitFeedbackPrompt';
import { api, deleteChildPhotos, Order, Product, orderApi, type PaymentView } from '../api';
import { checkingPayment, paymentRefusal, runOrderPayment } from '../services/orderPayment';
import { settlePendingOrder } from '../services/placeOrder';
import { storeState } from '../store/storeState';
import { formatINR } from '../utils/formatINR';
import { PaymentStatus } from '../components/PaymentStatus';
import { useLang } from '../i18n';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import '../components/photoConsent.css';
import type { Fit } from '../data/fit';
import { LIVE_CATEGORIES } from '../data/liveCategories';
import { ParentOrderDetail } from './ParentOrderDetail';
import ParentExchange from './ParentExchange';

interface StudentDetail {
  id: string;
  name: string;
  gr_number?: string;
  grade_name?: string;
  class_name?: string;
  section?: string;
  gender?: string;
  school_name?: string;
}


export default function Parent() {
  return (
    <Shell title="A little easier today.">
      <Routes>
        <Route index element={<Dashboard />} />
        <Route path="orders" element={<Orders />} />
        <Route path="orders/:orderId" element={<ParentOrderDetail />} />
        <Route path="orders/:orderId/exchange" element={<ParentExchange />} />
      </Routes>
    </Shell>
  );
}

function Dashboard() {
  const queryClient = useQueryClient();
  const { t } = useLang();
  const [confirmPhotoDelete, setConfirmPhotoDelete] = useState(false);
  const [photoDeleteState, setPhotoDeleteState] = useState<'idle' | 'working' | 'done' | 'error'>('idle');
  const { data: studentsData } = useQuery({
    queryKey: ['parent-students'],
    queryFn: () => api<{ results: any[] }>('/students/').catch(() => null),
  });

  const kids: StudentDetail[] =
    studentsData?.results && studentsData.results.length > 0
      ? studentsData.results.map((s: any) => ({
          id: s.id,
          name: s.name,
          gr_number: s.gr_number || '-',
          grade_name: s.grade_name || s.class_name || '-',
          class_name: s.class_name || '-',
          section: s.section || '-',
          gender: s.gender ? (s.gender === 'MALE' ? 'Male' : s.gender === 'FEMALE' ? 'Female' : s.gender) : '-',
          school_name: s.school_name || '-',
        }))
      : [];

  const [selectedId, setSelectedId] = useState<string>('');
  const selected: StudentDetail | undefined = kids.find((k) => k.id === selectedId) || kids[0];

  const [cartItems, setCartItems] = useState<CartItem[]>([]);

  const handleAddItem = (item: { product: Product; variantId: string; customisationData: Record<string, any>; measurement?: Fit }) => {
    setCartItems((prev) => [
      ...prev,
      {
        id: crypto.randomUUID(),
        product: item.product,
        variantId: item.variantId,
        variantSize: item.product.variants.find((v) => v.id === item.variantId)?.size,
        quantity: 1,
        customisationData: item.customisationData,
        measurement: item.measurement,
      },
    ]);
  };

  const handleRemoveItem = (id: string) => {
    setCartItems((prev) => prev.filter((it) => it.id !== id));
  };

  const rawStudent = studentsData?.results?.find((s: any) => s.id === selectedId);
  const studentProfile = rawStudent
    ? {
        id: rawStudent.id,
        school_id: rawStudent.school,
        school_name: rawStudent.school_name,
        city_id: rawStudent.city,
        grade_id: rawStudent.grade,
        grade_name: rawStudent.grade_name || rawStudent.class_name,
        gender: rawStudent.gender,
      }
    : null;

  const [activeCategory, setActiveCategory] = useState<'PT Uniform' | 'Uniform' | 'School Shoes' | 'Uniform Accessories' | 'Stationery' | 'ID Cards'>('Uniform');

  return (
    <>
      <div className="welcome-card">
        <div>
          <span className="eyebrow">READY WHEN YOU ARE</span>
          <h2>
            School essentials,
            <br />
            <i>sorted.</i>
          </h2>
          <p>Choose a child or standard to find tailored essentials.</p>
        </div>
      </div>

      <div className="student-picker">
        <div className="section-row">
          <h2>My children</h2>
        </div>
        {studentsData && kids.length === 0 && (
          <div className="kids-empty">
            <p>
              No child added yet. Pick your school and class in the shop, or add your child with the GR number
              when you check out.
            </p>
            <Link to="/" className="primary">
              Shop for my child
            </Link>
          </div>
        )}
        <div className="kids">
          {kids.map((k) => (
            <button
              onClick={() => {
                setSelectedId(k.id);
                setCartItems([]);
                setConfirmPhotoDelete(false);
                setPhotoDeleteState('idle');
              }}
              className={selected?.id === k.id ? 'kid selected' : 'kid'}
              key={k.id}
            >
              <span className="kid-avatar">{k.name[0]}</span>
              <span>
                <b>{k.name}</b>
                <small>{k.grade_name ? `Grade ${k.grade_name}` : `Class ${k.class_name}`} {k.section ? `${k.section} · ` : ' · '}{k.school_name}</small>
              </span>
              <span className="radio">{selected?.id === k.id ? <Check width={14} height={14} strokeWidth={2.5} /> : null}</span>
            </button>
          ))}
        </div>
      </div>

      {selected && (
        <div
          style={{
            background: 'var(--card-bg, #ffffff)',
            border: '1px solid var(--line, #dfe5dd)',
            borderRadius: '6px',
            padding: '1.25rem',
            margin: '1.5rem 0',
          }}
        >
          <div
            style={{
              display: 'flex',
              justifyContent: 'space-between',
              alignItems: 'center',
              borderBottom: '1px solid var(--line, #dfe5dd)',
              paddingBottom: '0.75rem',
              marginBottom: '1rem',
            }}
          >
            <div>
              <span
                style={{
                  fontSize: '0.75rem',
                  textTransform: 'uppercase',
                  letterSpacing: '0.05em',
                  color: '#6b7280',
                  fontWeight: 600,
                }}
              >
                STUDENT PROFILE (VIEW ONLY)
              </span>
              <h3 style={{ margin: '0.25rem 0 0', fontSize: '1.2rem' }}>
                {selected.name}
              </h3>
            </div>
            <span
              style={{
                fontSize: '0.75rem',
                padding: '0.25rem 0.6rem',
                borderRadius: '6px',
                background: '#f3f4f6',
                color: '#4b5563',
                fontWeight: 500,
              }}
            >
              Read-only
            </span>
          </div>

          <div
            style={{
              display: 'grid',
              gridTemplateColumns: 'repeat(auto-fit, minmax(140px, 1fr))',
              gap: '1rem',
              marginBottom: '1rem',
            }}
          >
            <div>
              <span style={{ fontSize: '0.75rem', color: '#6b7280', display: 'block' }}>
                GR Number
              </span>
              <strong style={{ fontSize: '0.95rem' }}>{selected.gr_number || '-'}</strong>
            </div>
            <div>
              <span style={{ fontSize: '0.75rem', color: '#6b7280', display: 'block' }}>
                Grade / Class
              </span>
              <strong style={{ fontSize: '0.95rem' }}>
                {selected.grade_name || selected.class_name || '-'}
              </strong>
            </div>
            <div>
              <span style={{ fontSize: '0.75rem', color: '#6b7280', display: 'block' }}>
                Section
              </span>
              <strong style={{ fontSize: '0.95rem' }}>{selected.section || '-'}</strong>
            </div>
            <div>
              <span style={{ fontSize: '0.75rem', color: '#6b7280', display: 'block' }}>
                Gender
              </span>
              <strong style={{ fontSize: '0.95rem' }}>{selected.gender || '-'}</strong>
            </div>
            <div>
              <span style={{ fontSize: '0.75rem', color: '#6b7280', display: 'block' }}>
                School
              </span>
              <strong style={{ fontSize: '0.95rem' }}>{selected.school_name || '-'}</strong>
            </div>
          </div>

          <div
            style={{
              background: '#f8fafc',
              borderLeft: '4px solid #3b82f6',
              padding: '0.6rem 0.85rem',
              borderRadius: '4px',
              fontSize: '0.85rem',
              color: '#334155',
            }}
          >
            ℹ Contact your school to correct this. Only school staff can update student records.
          </div>
        </div>
      )}

      {selected?.id && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(selected.id) && (
        <section className="photo-delete">
          <ListenButton text={t('photo.delete.listen')} />
          <p>{t('photo.delete.listen')}</p>
          {photoDeleteState === 'done' && <p>{t('photo.delete.done')}</p>}
          {photoDeleteState === 'error' && <p className="photo-delete-error">{t('photo.delete.error')}</p>}
          <div className="photo-consent-actions">
            {!confirmPhotoDelete ? (
              <button
                type="button"
                className="photo-consent-btn danger"
                onClick={() => {
                  setConfirmPhotoDelete(true);
                  setPhotoDeleteState('idle');
                }}
              >
                {t('photo.delete.action')}
              </button>
            ) : (
              <>
                <button
                  type="button"
                  className="photo-consent-btn danger"
                  disabled={photoDeleteState === 'working'}
                  onClick={async () => {
                    setPhotoDeleteState('working');
                    try {
                      await deleteChildPhotos(selected.id);
                      setPhotoDeleteState('done');
                      setConfirmPhotoDelete(false);
                    } catch {
                      setPhotoDeleteState('error');
                    }
                  }}
                >
                  {t('photo.delete.confirm')}
                </button>
                <button
                  type="button"
                  className="photo-consent-btn"
                  disabled={photoDeleteState === 'working'}
                  onClick={() => setConfirmPhotoDelete(false)}
                >
                  {t('photo.delete.cancel')}
                </button>
              </>
            )}
          </div>
        </section>
      )}

      <PaymentReturnNotice />
      {/* Category Tabs: Step-by-step Selection flow applies to Uniform, Shoes, Accessories */}
      <div className="section-row" style={{ marginTop: '2rem' }}>
        <div>
          <span className="eyebrow">STORE CATEGORIES</span>
          <h2>Shop Essentials</h2>
        </div>
      </div>
      <div className="chips">
        {LIVE_CATEGORIES.map((cat) => (
          <button
            key={cat}
            className={activeCategory === cat ? 'chip active' : 'chip'}
            onClick={() => setActiveCategory(cat)}
          >
            {cat}
          </button>
        ))}
      </div>

      <SelectionFlow
        key={selected?.id}
        category={activeCategory}
        studentProfile={studentProfile}
        cartItemCount={cartItems.length}
        onClearCart={() => setCartItems([])}
        onOrder={handleAddItem}
        onNavigateCategory={(cat) => {
          const next = LIVE_CATEGORIES.find((live) => live === cat);
          if (next) setActiveCategory(next);
        }}
      />

      <Cart
        items={cartItems}
        studentId={selected?.id}
        onClear={() => setCartItems([])}
        onRemoveItem={handleRemoveItem}
        onSuccess={() => {
          queryClient.invalidateQueries({ queryKey: ['orders'] });
        }}
      />
    </>
  );
}

function Orders() {
  const { t } = useLang();
  const queryClient = useQueryClient();
  const { data, isPending, isError } = useQuery({
    queryKey: ['orders'],
    queryFn: () => api<{ results: Order[] }>('/orders/'),
  });
  const { hash } = useLocation();
  const focusedId = hash.startsWith('#order-') ? hash.slice(7) : '';
  const focused = useQuery({
    queryKey: ['orders', focusedId],
    queryFn: () => api<Order>(`/orders/${encodeURIComponent(focusedId)}/`),
    enabled: Boolean(focusedId && data && !data.results.some(order => order.id === focusedId)),
  });
  const orders = useMemo(() => focused.data
    ? [focused.data, ...(data?.results ?? []).filter(order => order.id !== focused.data?.id)]
    : (data?.results ?? []), [data, focused.data]);
  useEffect(() => {
    if (focusedId) document.getElementById(`order-${focusedId}`)?.scrollIntoView();
  }, [orders, focusedId]);
  const [views, setViews] = useState<Record<string, PaymentView>>({});
  const [cooldowns, setCooldowns] = useState<Record<string, number>>({});
  const [busy, setBusy] = useState(false);
  const active = useRef(false);
  const autoChecked = useRef(new Set<string>());
  const visiblePayment = (order: Order) => {
    const latest = order.payment_view;
    const previous = views[order.id];
    if (!previous || (latest.state !== 'CHECKING' && latest.state !== 'NOT_PAID')) return latest;
    if (latest.last_checked_at && previous.last_checked_at &&
        Date.parse(latest.last_checked_at) > Date.parse(previous.last_checked_at)) return latest;
    return previous;
  };
  const update = (id: string, view: PaymentView) => setViews(previous => ({ ...previous, [id]: view }));
  // A saved online order that is now paid, released or moved to cash no longer holds the bag.
  useEffect(() => {
    for (const order of orders) {
      if (settlePendingOrder(order.id, visiblePayment(order))) storeState.clearCart();
    }
  });

  async function refresh(order: Order) {
    try {
      const result = await orderApi.reconcilePayment(order.id);
      update(order.id, result.payment_view);
      const settled = result.payment_view.state;
      if (settled !== order.payment_view.state && settled !== 'CHECKING' && settled !== 'NOT_PAID') {
        // A capture or release also moves the order's status and timeline: fetch them again.
        void queryClient.invalidateQueries({ queryKey: ['orders'] });
        void queryClient.invalidateQueries({ queryKey: ['payment-attention'] });
      }
      const until = Date.now() + result.retry_after_seconds * 1000;
      setCooldowns(previous => ({ ...previous, [order.id]: until }));
      window.setTimeout(() => setCooldowns(previous => previous[order.id] === until
        ? { ...previous, [order.id]: 0 } : previous), result.retry_after_seconds * 1000);
    } catch (error) {
      update(order.id, paymentRefusal(error) ?? checkingPayment(order.payment_view));
    }
  }

  useEffect(() => {
    if (busy) return;
    const pending = orders.filter(order =>
      order.payment_view.state === 'CHECKING' && !autoChecked.current.has(order.id));
    if (!pending.length || active.current) return;
    active.current = true;
    setBusy(true);
    for (const order of pending) autoChecked.current.add(order.id);
    void (async () => {
      try {
        // Render the original server state before checking its provider status.
        for (const order of pending) await refresh(order);
      } finally {
        active.current = false;
        setBusy(false);
      }
    })();
  }, [orders, busy]);

  async function act(order: Order, action: 'pay' | 'cod' | 'refresh') {
    if (active.current) return;
    active.current = true;
    setBusy(true);
    try {
      if (action === 'refresh') await refresh(order);
      if (action === 'pay') await runOrderPayment(order.id, view => update(order.id, view));
      if (action === 'cod') update(order.id, (await orderApi.switchToCod(order.id)).payment_view);
    } catch (error) {
      update(order.id, paymentRefusal(error) ?? checkingPayment(visiblePayment(order)));
    } finally {
      if (action !== 'refresh') {
        void queryClient.invalidateQueries({ queryKey: ['orders'] });
        void queryClient.invalidateQueries({ queryKey: ['payment-attention'] });
      }
      active.current = false;
      setBusy(false);
    }
  }

  return (
    <>
      <div className="section-row">
        <div>
          <span className="eyebrow">YOUR PURCHASES</span>
          <h2>My orders</h2>
        </div>
        <Link className="text-button" to="/parent">
          Shop again
        </Link>
      </div>

      {isPending ? (
        <div className="checkout-skeleton payment-orders-skeleton" aria-busy="true" />
      ) : isError ? (
        <p role="alert">{t('recovery.ordersError')}</p>
      ) : orders.length ? (
        orders.map((o) => (
          <article className="order-card" key={o.id} id={`order-${o.id}`}>
            <div className="section-row">
              <div>
                <b>{o.order_number}</b>
                <small>
                  {new Date(o.created_at).toLocaleDateString('en-IN')}
                </small>
              </div>
              <span className="status">{o.status}</span>
            </div>
            <p>
              {o.student_name} · <strong>{formatINR(Math.round(Number(o.total) * 100))}</strong>
            </p>
            <PaymentStatus payment={visiblePayment(o)} orderNumber={o.order_number}
              disabled={busy || Boolean(cooldowns[o.id])}
              onRefresh={() => void act(o, 'refresh')} onPay={() => void act(o, 'pay')}
              onCod={() => void act(o, 'cod')} />

            <Timeline order={o} />
            <Link className="text-button" to={'/parent/orders/' + o.id}>{t('tracking.details')}</Link>
            {o.status === 'DELIVERED' && (
              <div style={{ marginTop: '0.75rem' }}>
                <Link
                  to={`/parent/orders/${o.id}/exchange`}
                  className="text-button"
                  style={{ fontSize: '0.8125rem' }}
                >
                  {t('exchange.changeSize')} &rarr;
                </Link>
              </div>
            )}
            <FitFeedbackPrompt
              orderId={o.id}
              orderStatus={o.status}
              orderCreatedAt={o.created_at}
              onFeedbackSubmitted={() => queryClient.invalidateQueries({ queryKey: ['orders'] })}
            />
          </article>
        ))
      ) : (
        <div className="empty">
          <span>⌁</span>
          <h3>No orders yet</h3>
          <p>Your orders and live delivery timeline will appear here.</p>
          <Link className="primary" to="/parent">
            Browse catalogue
          </Link>
        </div>
      )}
    </>
  );
}
