import { useEffect, useState, useCallback, useRef } from 'react';
import { useNavigate, Link } from 'react-router-dom';
import { ArrowLeft } from '../components/ui/icons';
import { formatINR } from '../utils/formatINR';
import { parseIndianPhone, sanitizePhoneInput } from '../utils/phone';
import { useStoreState } from '../store/storeState';
import { SHOP_LINK, siteConfig } from '../siteConfig';
import { useStoreSchools } from '../data/catalog';
import { fitPayload } from '../data/fit';
import { buildOrderMessage, whatsappOrderUrl } from '../services/whatsappOrder';
import { orderErrorMessage, prepareOrder, submitOrder, clearPendingOrder, settlePendingOrder, type OrderPayload, type PlacedOrder } from '../services/placeOrder';
import { checkingPayment, paymentRefusal, runOrderPayment } from '../services/orderPayment';
import { PaymentStatus } from '../components/PaymentStatus';
import { useAuth } from '../auth';
import { useLang } from '../i18n';
import { classLabel } from '../i18n/labels';
import { api, ApiError, createWhatsAppReference, orderApi, type Order, type ParentChild, type PaymentView, type OrderQuote } from '../api';
import { ParentSignInSheet } from '../components/parent/ParentSignInSheet';
import { scrollPageTo } from '../motion/SmoothScroll';
import { hasStoreHistory } from '../components/BackButton';
import { isNativeApp } from '../native/nativePlatform';
import { requestPushPermissionAfterOrder } from '../native/push';
import { useNetworkStatus } from '../native/network';
import { revalidateCart } from '../native/cartRevalidate';
import '../components/cart/bagCheckout.css';

/**
 * Two ways to order:
 * - account: the parent signs in with mobile + OTP and picks their child from the
 *   school's records; the order is saved on the server (cash on delivery).
 * - whatsapp: when sign-in isn't possible, the written-out order goes to the store's
 *   WhatsApp and the store calls back. Only offered when a WhatsApp number is set.
 */
export function CheckoutPage() {
  const navigate = useNavigate();
  const { cart, subtotalPaise, clearCart, selection } = useStoreState();
  const { t } = useLang();
  const network = useNetworkStatus();
  const isOnline = network.connected;

  const [activeStep, setActiveStep] = useState<number>(1);
  const [mode, setMode] = useState<'account' | 'whatsapp'>('account');

  // Form Fields State
  const [parentName, setParentName] = useState('');
  const [parentMobile, setParentMobile] = useState('');
  const [studentName, setStudentName] = useState('');
  const [studentClass, setStudentClass] = useState(selection?.gradeName ? classLabel(selection.gradeName, t) : '');

  // Delivery State
  const [deliveryType, setDeliveryType] = useState<'HOME' | 'SCHOOL'>('HOME');
  const [pinCode, setPinCode] = useState('');
  const [addressLine1, setAddressLine1] = useState('');
  const [addressLine2, setAddressLine2] = useState('');
  const [city, setCity] = useState(selection?.cityName || '');
  const [state, setState] = useState('Gujarat');

  // Validation Errors
  const [errors, setErrors] = useState<Record<string, string>>({});

  // Placing the order
  const [placing, setPlacing] = useState(false);
  const [retrying, setRetrying] = useState(false);
  const [orderError, setOrderError] = useState('');
  const [placed, setPlaced] = useState<PlacedOrder | null>(null);

  // Online Payment & Quote State
  const [quote, setQuote] = useState<OrderQuote | null>(null);
  const [quoteLoading, setQuoteLoading] = useState(false);
  const [selectedMethod, setSelectedMethod] = useState<'ONLINE' | 'COD'>('COD');
  const [priceNotice, setPriceNotice] = useState('');
  const [onlineOrder, setOnlineOrder] = useState<PlacedOrder | null>(null);
  const [payment, setPayment] = useState<PaymentView | null>(null);
  const [paymentBusy, setPaymentBusy] = useState(false);
  const refreshLock = useRef(false);
  const refreshTimer = useRef<number | undefined>(undefined);
  const [refreshCoolingDown, setRefreshCoolingDown] = useState(false);
  useEffect(() => () => window.clearTimeout(refreshTimer.current), []);

  // WhatsApp hand-off (server-issued opaque reference, no PII in wa.me URL)
  const [waReference, setWaReference] = useState<string>('');
  const [waSending, setWaSending] = useState(false);
  const [sentOnWhatsApp, setSentOnWhatsApp] = useState(false);
  const [whatsappConfirmed, setWhatsappConfirmed] = useState(false);

  // Sign-in happens here, at order time, never earlier.
  // Mobile + OTP fills the parent; picking a child fills the student.
  const { user } = useAuth();
  const [signInOpen, setSignInOpen] = useState(false);
  const [child, setChild] = useState<ParentChild | null>(null);
  const isParent = user?.role === 'PARENT';
  const accountKey = isParent && user ? (user.id || user.username || user.phone || 'parent') : null;
  const prevAccountKeyRef = useRef<string | null>(accountKey);

  useEffect(() => {
    const identityChanged = prevAccountKeyRef.current !== accountKey;
    prevAccountKeyRef.current = accountKey;

    if (identityChanged) {
      setChild(null);
      setStudentName('');
      setStudentClass(selection?.gradeName ? classLabel(selection.gradeName, t) : '');
      setQuote(null);
      setPriceNotice('');
      setOrderError('');
      setErrors({});
      setOnlineOrder(null);
      setPayment(null);
      setWhatsappConfirmed(false);
      if (!isParent) {
        setParentMobile('');
        setParentName('');
      }
    }

    if (!isParent || !user) return;
    setMode('account');
    const verified = parseIndianPhone(user.phone || '').digits;
    if (verified) setParentMobile(verified);
    const fullName = [user.first_name, user.last_name].filter(Boolean).join(' ').trim();
    if (fullName) setParentName(fullName);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [accountKey, isParent, user]);

  useEffect(() => {
    setWhatsappConfirmed(false);
  }, [mode, deliveryType, parentName, parentMobile, studentName, studentClass, addressLine1, city, pinCode, cart]);

  const handleChildChosen = (picked: ParentChild | null) => {
    setSignInOpen(false);
    if (!picked) return;
    setMode('account');
    setChild(picked);
    setStudentName(picked.name);
    setStudentClass(classLabel(picked.grade_name || picked.class_name, t));
  };

  // Only offer the delivery choices the child's school accepts.
  const {
    data: schools = [],
    isLoading: schoolsLoading,
    isError: schoolsError,
    refetch: refetchSchools,
  } = useStoreSchools();
  const targetSchoolId = child?.school || selection?.schoolId;
  const school = schools.find((s) => s.id === targetSchoolId);
  const deliverySettingsPending = Boolean(targetSchoolId && schoolsLoading && !school);
  const deliverySettingsFailed = Boolean(targetSchoolId && !schoolsLoading && (schoolsError || !school));
  const canDeliverHome = school ? school.homeDelivery : !targetSchoolId;
  const canCollect = school ? school.schoolPickup : !targetSchoolId;
  const noDeliveryAvailable = !deliverySettingsPending && !deliverySettingsFailed && !canDeliverHome && !canCollect;
  useEffect(() => {
    if (deliveryType === 'HOME' && !canDeliverHome && canCollect) setDeliveryType('SCHOOL');
    if (deliveryType === 'SCHOOL' && !canCollect && canDeliverHome) setDeliveryType('HOME');
  }, [deliveryType, canDeliverHome, canCollect]);

  // Items were picked for one school; the child must be at that school.
  const wrongSchool = Boolean(child && selection?.schoolId && child.school !== selection.schoolId);

  // The server charges exactly the items' prices: no extra tax or delivery lines.
  const totalPaise = subtotalPaise;
  const whatsappAvailable = Boolean(siteConfig.whatsappNumber);
  const parsedMobile = parseIndianPhone(parentMobile);

  const validateStep1 = () => {
    const errs: Record<string, string> = {};
    if (!parentName.trim()) errs.parentName = t('co.err.name');
    if (mode === 'account') {
      // Before sign-in there is no child to choose yet, so ask for the sign-in first.
      if (!isParent) errs.child = t('co.err.signIn');
      else if (!child) errs.child = t('co.err.child');
      else if (wrongSchool) errs.child = t('co.err.otherSchool');
    } else {
      if (!parsedMobile.valid) errs.parentMobile = t('co.err.mobile');
      if (!studentName.trim()) errs.studentName = t('co.err.student');
      if (!studentClass.trim()) errs.studentClass = t('co.err.class');
    }
    setErrors(errs);
    return Object.keys(errs).length === 0;
  };

  const validateStep2 = () => {
    const errs: Record<string, string> = {};
    if (deliverySettingsPending || deliverySettingsFailed || noDeliveryAvailable) {
      errs.delivery = 'Delivery settings are unavailable for this school. Retry loading before continuing.';
    } else if (deliveryType === 'HOME' && !canDeliverHome) {
      errs.delivery = 'Home delivery is not available for this school.';
    } else if (deliveryType === 'SCHOOL' && !canCollect) {
      errs.delivery = 'School pickup is not available for this school.';
    }
    if (!errs.delivery && deliveryType === 'HOME') {
      if (!/^\d{6}$/.test(pinCode.trim())) errs.pinCode = t('co.err.pin');
      if (!addressLine1.trim()) errs.addressLine1 = t('co.err.address');
      if (!city.trim()) errs.city = t('co.err.city');
      if (!state.trim()) errs.state = t('co.err.state');
    }
    setErrors(errs);
    return Object.keys(errs).length === 0;
  };

  const homeAddress = [addressLine1, addressLine2, city, state, pinCode].map((part) => part.trim()).filter(Boolean).join(', ');

  const fetchQuote = useCallback(async () => {
    if (!child || cart.length === 0) return;
    setQuoteLoading(true);
    setOrderError('');
    try {
      const q = await orderApi.quote({
        student: child.id,
        fulfillment_type: deliveryType === 'HOME' ? 'HOME_DELIVERY' : 'SCHOOL_PICKUP',
        items: cart.map((item) => ({
          variant: item.variantId,
          quantity: item.quantity,
          ...(item.measurement ? { fit: fitPayload(item.measurement) } : {}),
        })),
      });
      setQuote(q);
      if (q.payment_methods.includes('ONLINE')) {
        setSelectedMethod('ONLINE');
      } else {
        setSelectedMethod('COD');
      }
    } catch (error) {
      setQuote(null);
      setSelectedMethod('COD');
      setOrderError(t(orderErrorMessage(error)));
    } finally {
      setQuoteLoading(false);
    }
  }, [child, cart, deliveryType, t]);

  useEffect(() => {
    if (activeStep === 3 && mode === 'account' && child) {
      fetchQuote();
    }
  }, [activeStep, mode, child, fetchQuote]);

  const applyPayment = useCallback((orderId: string, view: PaymentView) => {
    setPayment(view);
    const bought = settlePendingOrder(orderId, view);
    if (view.receipt) clearPendingOrder();
    if (bought || view.receipt) clearCart();
  }, [clearCart]);

  const switchOrderToCod = async (order: PlacedOrder) => {
    setOnlineOrder(order);
    setPayment(order.payment_view);
    setPaymentBusy(true);
    try {
      const switched = await orderApi.switchToCod(order.id);
      clearPendingOrder();
      clearCart();
      setOnlineOrder(null);
      setPayment(null);
      setPlaced({ ...order, payment_method: 'COD', payment_view: switched.payment_view });
      scrollPageTo(0);
      if (isNativeApp()) requestPushPermissionAfterOrder().catch(() => {});
    } catch (error) {
      applyPayment(order.id, paymentRefusal(error) ?? checkingPayment(order.payment_view));
    } finally {
      setPaymentBusy(false);
    }
  };

  const refreshPayment = async (order: PlacedOrder) => {
    if (refreshLock.current) return;
    refreshLock.current = true;
    setPaymentBusy(true);
    try {
      const result = await orderApi.reconcilePayment(order.id);
      applyPayment(order.id, result.payment_view);
      setRefreshCoolingDown(true);
      refreshTimer.current = window.setTimeout(() => {
        refreshLock.current = false;
        setRefreshCoolingDown(false);
      }, result.retry_after_seconds * 1000);
    } catch (error) {
      applyPayment(order.id, paymentRefusal(error) ?? checkingPayment(payment ?? order.payment_view));
      refreshLock.current = false;
    } finally {
      setPaymentBusy(false);
    }
  };

  const initiateOnlinePayment = async (order: PlacedOrder) => {
    setPayment(order.payment_view);
    setPaymentBusy(true);
    try {
      await runOrderPayment(order.id, (view) => applyPayment(order.id, view));
    } catch (error) {
      applyPayment(order.id, paymentRefusal(error) ?? checkingPayment(order.payment_view));
    } finally {
      setPaymentBusy(false);
    }
  };

  const pendingOrderId = payment?.state === 'CHECKING' && !paymentBusy ? onlineOrder?.id : undefined;
  useEffect(() => {
    if (!pendingOrderId) return;
    let stopped = false;
    let timer: number | undefined;
    const stopAt = Date.now() + 120_000;
    async function poll() {
      try {
        const order = await api<Order>(`/orders/${pendingOrderId}/`);
        if (stopped) return;
        const view = order.payment_view;
        if (view.receipt || view.state === 'RELEASED' || view.state === 'COD_DUE') {
          applyPayment(order.id, view);
          return;
        }
      } catch {
        // Keep the last payment status visible until a check can confirm a result.
      }
      if (!stopped && Date.now() < stopAt) timer = window.setTimeout(poll, 3_000);
    }
    timer = window.setTimeout(poll, 3_000);
    return () => {
      stopped = true;
      window.clearTimeout(timer);
    };
  }, [pendingOrderId]);

  const effectiveTotalPaise = quote ? quote.total_paise : totalPaise;

  const handlePlaceOrder = async () => {
    if (!child || placing) return;
    if (!isOnline) {
      setOrderError('Connect to the internet to place your order.');
      return;
    }
    setOrderError('');
    setPriceNotice('');
    setPlacing(true);
    setRetrying(false);

    // Re-check prices and stock with server before completing checkout
    const diff = await revalidateCart(cart, selection);
    if (diff.hasChanges) {
      if (diff.priceChanges.length > 0) {
        const itemNames = diff.priceChanges.map((p) => p.item.name).join(', ');
        setOrderError(`Prices have changed for: ${itemNames}. Please review your bag before placing.`);
        setPlacing(false);
        return;
      }
      if (diff.stockChanges.length > 0) {
        const itemNames = diff.stockChanges.map((s) => s.item.name).join(', ');
        setOrderError(`The following items are currently out of stock: ${itemNames}. Please update your bag.`);
        setPlacing(false);
        return;
      }
    }
    const verifiedPhone = isParent && user?.phone ? parseIndianPhone(user.phone).digits : parsedMobile.digits;
    const contact = { recipient_name: parentName.trim(), phone: verifiedPhone || parentMobile.trim() };
    const draft: Omit<OrderPayload, 'idempotency_key'> = {
      student: child.id,
      fulfillment_type: deliveryType === 'HOME' ? 'HOME_DELIVERY' : 'SCHOOL_PICKUP',
      payment_method: selectedMethod,
      expected_total_paise: effectiveTotalPaise,
      delivery_details:
        deliveryType === 'HOME'
          ? {
              ...contact,
              address: [addressLine1, addressLine2].map((part) => part.trim()).filter(Boolean).join(', '),
              city: city.trim(),
              state: state.trim(),
              pincode: pinCode.trim(),
            }
          : contact,
      // Each shirt or trouser carries the measurement it was sized from (Prompt 23).
      items: cart.map((item) => ({
        variant: item.variantId,
        quantity: item.quantity,
        ...(item.measurement ? { fit: fitPayload(item.measurement) } : {}),
      })),
    };

    try {
      // The same items find the order already placed for them, whatever payment was picked now.
      let order = await submitOrder(prepareOrder(draft), () => setRetrying(true));
      if (order.status === 'CANCELLED') {
        // That earlier order was released or cancelled: this checkout is a new order.
        clearPendingOrder();
        order = await submitOrder(prepareOrder(draft), () => setRetrying(true));
      }
      if (order.payment_method !== 'ONLINE') {
        clearPendingOrder();
        setPlaced(order);
        clearCart();
        scrollPageTo(0);
        if (isNativeApp()) requestPushPermissionAfterOrder().catch(() => {});
      } else if (selectedMethod === 'COD') {
        // An unpaid online order already holds these items and the parent now wants cash.
        // The server checks Razorpay first and refuses while a payment may still go through.
        await switchOrderToCod(order);
      } else {
        setOnlineOrder(order);
        await initiateOnlinePayment(order);
      }
    } catch (error: any) {
      if (error instanceof ApiError && error.status === 409 && (error.data?.code === 'price_changed' || String(error.data?.detail || '').includes('Price changed'))) {
        setPriceNotice(t('co.priceChanged'));
        if (error.data?.quote) {
          setQuote(error.data.quote as OrderQuote);
        } else {
          await fetchQuote();
        }
      } else {
        setOrderError(t(orderErrorMessage(error)));
      }
    } finally {
      setPlacing(false);
      setRetrying(false);
    }
  };

  const orderMessage = buildOrderMessage({
    reference: waReference || 'PENDING',
    schoolName: school?.name || selection?.schoolName,
    deliveryType,
    items: cart,
    totalPaise: effectiveTotalPaise,
  });
  const whatsappUrl = whatsappAvailable && waReference ? whatsappOrderUrl(siteConfig.whatsappNumber, orderMessage) : '';

  const handleSendWhatsApp = async () => {
    if (!whatsappConfirmed) {
      setErrors((prev) => ({
        ...prev,
        whatsappConfirm: 'Please confirm your order details and mobile number first.',
      }));
      return;
    }
    if (!whatsappAvailable || waSending) return;
    setOrderError('');
    setWaSending(true);
    try {
      const mobile = parsedMobile.valid ? parsedMobile.formatted : parentMobile.trim();
      const res = await createWhatsAppReference({
        school_id: school?.id || selection?.schoolId || null,
        student_name: studentName.trim(),
        student_class: studentClass.trim(),
        parent_name: parentName.trim(),
        parent_mobile: mobile,
        delivery_type: deliveryType,
        address: deliveryType === 'HOME' ? homeAddress : '',
        items: cart.map((item) => ({
          name: item.name,
          size: item.size,
          quantity: item.quantity,
          pricePaise: item.pricePaise,
        })),
        total_paise: effectiveTotalPaise,
      });
      setWaReference(res.reference);
      const msg = buildOrderMessage({
        reference: res.reference,
        schoolName: school?.name || selection?.schoolName,
        deliveryType,
        items: cart,
        totalPaise: effectiveTotalPaise,
      });
      window.open(whatsappOrderUrl(siteConfig.whatsappNumber, msg), '_blank', 'noopener,noreferrer');
      setSentOnWhatsApp(true);
      scrollPageTo(0);
    } catch (err) {
      setOrderError(err instanceof Error ? err.message : 'Could not prepare WhatsApp order reference.');
    } finally {
      setWaSending(false);
    }
  };

  if (onlineOrder && payment) {
    return <div className="order-confirmed-wrap container">
      <div className="order-confirmed-card">
        {paymentBusy ? <div className="checkout-skeleton payment-orders-skeleton" aria-busy="true" /> :
          <PaymentStatus
            payment={payment}
            orderNumber={onlineOrder.order_number}
            disabled={paymentBusy || refreshCoolingDown}
            onRefresh={() => void refreshPayment(onlineOrder)}
            onPay={() => void initiateOnlinePayment(onlineOrder)}
            onCod={() => void switchOrderToCod(onlineOrder)}
          />}
        <Link to={`/parent/orders#order-${onlineOrder.id}`} className="btn btn-primary">
          {t('co.placed.myOrders')}
        </Link>
      </div>
    </div>;
  }

  // The server saved the order.
  if (placed) {
    const placedTotal = formatINR(Math.round(parseFloat(placed.total) * 100));
    const collect = placed.fulfillment_type === 'SCHOOL_PICKUP';
    return (
      <div className="order-confirmed-wrap container">
        <div className="order-confirmed-card">
          <h1 className="confirmed-heading">
            {t('co.placed.title')}
          </h1>
          <div className="order-num-label">{t('co.placed.number', { n: placed.order_number })}</div>

          <div className="confirmed-steps">
            <div className="confirmed-step-row">
              <span className="step-circle">1</span>
              <span>
                {t('co.placed.saved', { name: placed.student_name || studentName })}
              </span>
            </div>
            <div className="confirmed-step-row">
              <span className="step-circle">2</span>
              <span>
                {collect
                  ? t('co.placed.collect', { school: school?.name || t('co.yourSchool'), total: placedTotal })
                  : t('co.placed.home', { total: placedTotal })}
              </span>
            </div>
            <div className="confirmed-step-row">
              <span className="step-circle">3</span>
              <span>{t('co.exchange')}</span>
            </div>
          </div>

          <div className="confirmed-actions">
            <Link to="/parent/orders" className="btn btn-primary">
              {t('co.placed.myOrders')}
            </Link>
            <Link to="/" className="btn btn-text">
              {t('co.backHome')}
            </Link>
          </div>
        </div>
      </div>
    );
  }

  // Honest hand-off: the order counts only once the parent presses Send in WhatsApp.
  if (sentOnWhatsApp) {
    return (
      <div className="order-confirmed-wrap container">
        <div className="order-confirmed-card">
          <h1 className="confirmed-heading">{t('co.wa.title')}</h1>
          <div className="order-num-label">{t('co.wa.ref', { ref: waReference })}</div>

          <div className="confirmed-steps">
            <div className="confirmed-step-row">
              <span className="step-circle">1</span>
              <span>{t('co.wa.step1')}</span>
            </div>
            <div className="confirmed-step-row">
              <span className="step-circle">2</span>
              <span>
                {deliveryType === 'HOME'
                  ? t('co.wa.step2home', { mobile: parentMobile })
                  : t('co.wa.step2school', { mobile: parentMobile })}
              </span>
            </div>
            <div className="confirmed-step-row">
              <span className="step-circle">3</span>
              <span>{t('co.wa.step3', { total: formatINR(totalPaise) })}</span>
            </div>
          </div>

          <div className="confirmed-actions">
            <a href={whatsappUrl} target="_blank" rel="noopener noreferrer" className="btn btn-primary">
              {t('co.wa.again')}
            </a>
            <button
              type="button"
              className="btn btn-outline"
              onClick={() => {
                clearCart();
                navigate('/');
              }}
            >
              {t('co.wa.sent')}
            </button>
            <button type="button" className="btn btn-text" onClick={() => setSentOnWhatsApp(false)}>
              {t('co.wa.change')}
            </button>
          </div>
        </div>
      </div>
    );
  }

  if (cart.length === 0) {
    return (
      <div className="checkout-empty container">
        <h2>{t('bag.empty')}</h2>
        <p>{t('bag.emptySub')}</p>
        <Link to="/" className="btn btn-primary">
          {t('co.backHome')}
        </Link>
      </div>
    );
  }

  return (
    <div className="checkout-page container">
      <div className="checkout-header">
        <button
          type="button"
          className="checkout-back-link"
          onClick={() => (hasStoreHistory() ? navigate(-1) : navigate(SHOP_LINK))}
        >
          <ArrowLeft width={16} height={16} /> {t('co.back')}
        </button>
        <h1 className="checkout-title">{t('co.title')}</h1>
      </div>

      <ParentSignInSheet
        open={signInOpen}
        onClose={() => setSignInOpen(false)}
        onDone={handleChildChosen}
        schoolName={selection?.schoolName}
      />

      <div className="checkout-layout">
        {/* Left Column: 3 Stepped Sections */}
        <div className="checkout-steps-col">
          {/* Section 1: Contact */}
          <section className={`checkout-section ${activeStep === 1 ? 'is-active' : 'is-collapsed'}`}>
            <div
              className="section-step-header"
              onClick={() => activeStep > 1 && setActiveStep(1)}
            >
              <div className="step-badge">1</div>
              <h2 className="step-header-title">{t('co.s1')}</h2>
              {activeStep > 1 && <span className="step-edit-btn">{t('co.edit')}</span>}
            </div>

            {activeStep === 1 ? (
              <div className="step-body">
                {mode === 'account' ? (
                  <>
                    {!isParent ? (
                      <div className="checkout-signin">
                        <div>
                          <strong>{t('co.signin.title')}</strong>
                          <span>{t('co.signin.sub')}</span>
                        </div>
                        <button type="button" className="btn btn-primary" onClick={() => setSignInOpen(true)}>
                          {t('co.signin.btn')}
                        </button>
                      </div>
                    ) : child ? (
                      <div className="checkout-child">
                        <span>{t('co.orderingFor')}</span>
                        <strong>{child.name}</strong>
                        <span>
                          {[classLabel(child.grade_name || child.class_name, t), child.section && t('co.section', { s: child.section })]
                            .filter(Boolean)
                            .join(' · ')}{' '}
                          · {child.school_name}
                        </span>
                        {parentMobile && <span>{t('co.verified', { mobile: `${parentMobile.slice(0, 5)} ${parentMobile.slice(5)}` })}</span>}
                        <button type="button" className="psi-link" onClick={() => setSignInOpen(true)}>
                          {t('nav.change')}
                        </button>
                      </div>
                    ) : (
                      <button type="button" className="btn btn-primary" onClick={() => setSignInOpen(true)}>
                        {t('co.chooseChild')}
                      </button>
                    )}

                    {wrongSchool && (
                      <p className="field-err" role="alert">
                        {t('co.wrongSchool', { bagSchool: selection?.schoolName ?? '', name: child?.name ?? '', childSchool: child?.school_name ?? '' })}
                      </p>
                    )}
                    {errors.child && !wrongSchool && <span className="field-err">{errors.child}</span>}

                    {isParent && (
                      <div className="form-group">
                        <label className="input-label" htmlFor="parent-name">{t('co.yourName')}</label>
                        <input
                          id="parent-name"
                          type="text"
                          autoComplete="name"
                          className={`input-control ${errors.parentName ? 'input-has-err' : ''}`}
                          placeholder={t('co.namePlaceholder')}
                          value={parentName}
                          onChange={(e) => setParentName(e.target.value)}
                        />
                        {errors.parentName && <span className="field-err">{errors.parentName}</span>}
                      </div>
                    )}

                    {whatsappAvailable && !child && (
                      <button
                        type="button"
                        className="psi-link"
                        onClick={() => {
                          setErrors({});
                          setOrderError('');
                          setMode('whatsapp');
                        }}
                      >
                        {t('co.useWhatsApp')}
                      </button>
                    )}
                  </>
                ) : (
                  <>
                    <div className="form-grid-2">
                      <div className="form-group">
                        <label className="input-label" htmlFor="parent-name">{t('co.yourName')}</label>
                        <input
                          id="parent-name"
                          type="text"
                          autoComplete="name"
                          className={`input-control ${errors.parentName ? 'input-has-err' : ''}`}
                          placeholder={t('co.namePlaceholder')}
                          value={parentName}
                          onChange={(e) => setParentName(e.target.value)}
                        />
                        {errors.parentName && <span className="field-err">{errors.parentName}</span>}
                      </div>

                      <div className="form-group">
                        <label className="input-label" htmlFor="parent-mobile">{t('co.mobile')}</label>
                        <input
                          id="parent-mobile"
                          type="tel"
                          inputMode="tel"
                          autoComplete="tel"
                          maxLength={20}
                          className={`input-control ${errors.parentMobile ? 'input-has-err' : ''}`}
                          placeholder={t('co.mobilePlaceholder')}
                          value={parentMobile}
                          onChange={(e) => setParentMobile(sanitizePhoneInput(e.target.value))}
                          onBlur={() => {
                            const parsed = parseIndianPhone(parentMobile);
                            if (parsed.valid) setParentMobile(parsed.digits);
                          }}
                        />
                        {errors.parentMobile && <span className="field-err">{errors.parentMobile}</span>}
                      </div>
                    </div>

                    <div className="form-grid-2">
                      <div className="form-group">
                        <label className="input-label" htmlFor="student-name">{t('co.childName')}</label>
                        <input
                          id="student-name"
                          type="text"
                          className={`input-control ${errors.studentName ? 'input-has-err' : ''}`}
                          placeholder={t('co.childNamePlaceholder')}
                          value={studentName}
                          onChange={(e) => setStudentName(e.target.value)}
                        />
                        {errors.studentName && <span className="field-err">{errors.studentName}</span>}
                      </div>

                      <div className="form-group">
                        <label className="input-label" htmlFor="student-class">{t('co.class')}</label>
                        <input
                          id="student-class"
                          type="text"
                          className={`input-control ${errors.studentClass ? 'input-has-err' : ''}`}
                          placeholder={t('co.classPlaceholder')}
                          value={studentClass}
                          onChange={(e) => setStudentClass(e.target.value)}
                        />
                        {errors.studentClass && <span className="field-err">{errors.studentClass}</span>}
                      </div>
                    </div>

                    <button
                      type="button"
                      className="psi-link"
                      onClick={() => {
                        setErrors({});
                        setOrderError('');
                        if (isParent && user?.phone) {
                          const verified = parseIndianPhone(user.phone).digits;
                          if (verified) setParentMobile(verified);
                        }
                        setMode('account');
                      }}
                    >
                      {t('co.useSignIn')}
                    </button>
                  </>
                )}

                {/* Before sign-in "Next" can only answer "sign in first", and two big
                    green buttons on a phone left parents unsure which to press. */}
                {(mode !== 'account' || isParent) && (
                  <button
                    type="button"
                    className="btn btn-primary step-next-btn"
                    onClick={() => {
                      if (validateStep1()) setActiveStep(2);
                    }}
                  >
                    {t('co.next')}
                  </button>
                )}
              </div>
            ) : (
              <div className="step-summary-view">
                <span>{parentName} · {parentMobile}</span>
                <span>{t('co.summaryChild', { name: studentName, cls: studentClass })}</span>
              </div>
            )}
          </section>

          {/* Section 2: Delivery */}
          <section className={`checkout-section ${activeStep === 2 ? 'is-active' : 'is-collapsed'}`}>
            <div
              className="section-step-header"
              onClick={() => activeStep > 2 && setActiveStep(2)}
            >
              <div className="step-badge">2</div>
              <h2 className="step-header-title">{t('co.s2')}</h2>
              {activeStep > 2 && <span className="step-edit-btn">{t('co.edit')}</span>}
            </div>

            {activeStep === 2 ? (
              <div className="step-body">
                {deliverySettingsPending ? (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 'var(--space-3)' }} aria-busy="true" role="status">
                    <div className="checkout-skeleton" style={{ height: 64 }} />
                    <div className="checkout-skeleton" style={{ height: 64 }} />
                  </div>
                ) : deliverySettingsFailed ? (
                  <div className="checkout-notice-banner" role="alert">
                    <p style={{ margin: '0 0 var(--space-3)' }}>
                      Could not load delivery options for this school. Check your connection and try again.
                    </p>
                    <button type="button" className="btn btn-outline" onClick={() => void refetchSchools()}>
                      Retry
                    </button>
                  </div>
                ) : noDeliveryAvailable ? (
                  <div className="checkout-notice-banner" role="alert">
                    <p style={{ margin: 0 }}>
                      Neither home delivery nor school pickup is enabled for this school right now.
                    </p>
                  </div>
                ) : (
                <div className="delivery-radio-group">
                  {canDeliverHome && (
                    <label className={`delivery-radio-card ${deliveryType === 'HOME' ? 'is-selected' : ''}`}>
                      <input
                        type="radio"
                        name="deliveryType"
                        checked={deliveryType === 'HOME'}
                        onChange={() => setDeliveryType('HOME')}
                      />
                      <div>
                        <strong>{t('co.home')}</strong>
                        <p>{t('co.homeSub')}</p>
                      </div>
                    </label>
                  )}

                  {canCollect && (
                    <label className={`delivery-radio-card ${deliveryType === 'SCHOOL' ? 'is-selected' : ''}`}>
                      <input
                        type="radio"
                        name="deliveryType"
                        checked={deliveryType === 'SCHOOL'}
                        onChange={() => setDeliveryType('SCHOOL')}
                      />
                      <div>
                        <strong>{t('co.collect')}</strong>
                        <p>{t('co.collectSub', { school: school?.name || t('co.yourSchool') })}</p>
                      </div>
                    </label>
                  )}
                </div>
                )}

                {errors.delivery && <span className="field-err" role="alert">{errors.delivery}</span>}

                {deliveryType === 'HOME' && (
                  <div className="address-form-fields">
                    <div className="form-grid-2">
                      <div className="form-group">
                        <label className="input-label" htmlFor="pincode">{t('co.pin')}</label>
                        <input
                          id="pincode"
                          type="text"
                          inputMode="numeric"
                          maxLength={6}
                          autoComplete="postal-code"
                          className={`input-control ${errors.pinCode ? 'input-has-err' : ''}`}
                          placeholder={t('co.pinPlaceholder')}
                          value={pinCode}
                          onChange={(e) => setPinCode(e.target.value.replace(/\D/g, ''))}
                        />
                        {errors.pinCode && <span className="field-err">{errors.pinCode}</span>}
                      </div>

                      <div className="form-group">
                        <label className="input-label" htmlFor="city">{t('co.city')}</label>
                        <input
                          id="city"
                          type="text"
                          autoComplete="address-level2"
                          className={`input-control ${errors.city ? 'input-has-err' : ''}`}
                          value={city}
                          onChange={(e) => setCity(e.target.value)}
                        />
                        {errors.city && <span className="field-err">{errors.city}</span>}
                      </div>
                    </div>

                    <div className="form-group">
                      <label className="input-label" htmlFor="addr-1">{t('co.addr1')}</label>
                      <input
                        id="addr-1"
                        type="text"
                        autoComplete="street-address"
                        className={`input-control ${errors.addressLine1 ? 'input-has-err' : ''}`}
                        placeholder={t('co.addr1Placeholder')}
                        value={addressLine1}
                        onChange={(e) => setAddressLine1(e.target.value)}
                      />
                      {errors.addressLine1 && <span className="field-err">{errors.addressLine1}</span>}
                    </div>

                    <div className="form-group">
                      <label className="input-label" htmlFor="addr-2">{t('co.addr2')}</label>
                      <input
                        id="addr-2"
                        type="text"
                        className="input-control"
                        placeholder={t('co.addr2Placeholder')}
                        value={addressLine2}
                        onChange={(e) => setAddressLine2(e.target.value)}
                      />
                    </div>
                  </div>
                )}

                <button
                  type="button"
                  className="btn btn-primary step-next-btn"
                  disabled={deliverySettingsPending || deliverySettingsFailed || noDeliveryAvailable}
                  onClick={() => {
                    if (validateStep2()) setActiveStep(3);
                  }}
                >
                  {t('co.next')}
                </button>
              </div>
            ) : activeStep > 2 ? (
              <div className="step-summary-view">
                <span>
                  {deliveryType === 'HOME'
                    ? t('co.summaryHome', { address: `${addressLine1}, ${city} (${pinCode})` })
                    : t('co.summaryCollect', { school: school?.name || t('co.yourSchool') })}
                </span>
              </div>
            ) : null}
          </section>

          {/* Section 3: Payment */}
          <section className={`checkout-section ${activeStep === 3 ? 'is-active' : 'is-collapsed'}`}>
            <div className="section-step-header">
              <div className="step-badge">3</div>
              <h2 className="step-header-title">{t('co.s3')}</h2>
            </div>

            {activeStep === 3 && (
              <div className="step-body">
                {priceNotice && (
                  <div className="checkout-notice-banner" role="alert">
                    {priceNotice}
                  </div>
                )}

                {quoteLoading ? (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 'var(--space-3)', marginBottom: 'var(--space-4)' }}>
                    <div className="checkout-skeleton" style={{ height: 56 }} />
                    <div className="checkout-skeleton" style={{ height: 56 }} />
                  </div>
                ) : (
                  <div className="delivery-radio-group" style={{ marginBottom: 'var(--space-4)' }}>
                    {quote && !quote.payment_methods.includes('ONLINE') && (
                      <p>{t('co.onlineUnavailable')}</p>
                    )}
                    {quote?.payment_methods.includes('ONLINE') && (
                      <label className={`delivery-radio-card ${selectedMethod === 'ONLINE' ? 'is-selected' : ''}`}>
                        <input
                          type="radio"
                          name="paymentMethod"
                          value="ONLINE"
                          checked={selectedMethod === 'ONLINE'}
                          onChange={() => setSelectedMethod('ONLINE')}
                        />
                        <div>
                          <strong>{t('co.method.online')}</strong>
                          <p>{t('co.legal')}</p>
                        </div>
                      </label>
                    )}
                    <label className={`delivery-radio-card ${selectedMethod === 'COD' ? 'is-selected' : ''}`}>
                      <input
                        type="radio"
                        name="paymentMethod"
                        value="COD"
                        checked={selectedMethod === 'COD'}
                        onChange={() => setSelectedMethod('COD')}
                      />
                      <div>
                        <strong>{t('co.method.cod')}</strong>
                        <p>{t('co.cashSub')}</p>
                      </div>
                    </label>
                  </div>
                )}

                {!onlineOrder && (
                  <>
                    {mode === 'account' ? (
                      <>
                        <button
                          type="button"
                          className="btn btn-primary pay-now-btn"
                          onClick={handlePlaceOrder}
                          disabled={placing || quoteLoading || !isOnline}
                          aria-busy={placing}
                        >
                          {!isOnline
                            ? 'Connect to the internet to place your order'
                            : placing
                            ? retrying
                              ? t('co.retrying')
                              : t('co.placing')
                            : selectedMethod === 'ONLINE'
                            ? `${t('co.payNow')} · ${formatINR(effectiveTotalPaise)}`
                            : t('co.place', { total: formatINR(effectiveTotalPaise) })}
                        </button>
                        {orderError && (
                          <p className="field-err checkout-order-error" role="alert">
                            {orderError}
                          </p>
                        )}
                        <p className="checkout-legal-note">
                          {t('co.legal')} <Link to="/terms">{t('co.terms')}</Link> · <Link to="/refunds">{t('co.refunds')}</Link> ·{' '}
                          <Link to="/privacy">{t('co.privacy')}</Link>
                        </p>
                      </>
                    ) : whatsappAvailable ? (
                      <>
                        <div className="wa-preview-box" data-testid="whatsapp-preview">
                          <h3 className="wa-preview-title">Review order before opening WhatsApp</h3>
                          <dl className="wa-preview-meta">
                            <div>
                              <dt>Recipient mobile</dt>
                              <dd>+91 {parsedMobile.valid ? parsedMobile.formatted : parentMobile}</dd>
                            </div>
                            <div>
                              <dt>Student</dt>
                              <dd>{studentName} ({studentClass})</dd>
                            </div>
                            <div>
                              <dt>Delivery</dt>
                              <dd>
                                {deliveryType === 'HOME'
                                  ? homeAddress
                                  : `Collect at ${school?.name || selection?.schoolName || t('co.yourSchool')}`}
                              </dd>
                            </div>
                          </dl>
                          <pre className="wa-preview-message">{orderMessage}</pre>
                          <label className="wa-confirm-check">
                            <input
                              type="checkbox"
                              checked={whatsappConfirmed}
                              onChange={(e) => {
                                setWhatsappConfirmed(e.target.checked);
                                if (e.target.checked && errors.whatsappConfirm) {
                                  setErrors((prev) => ({ ...prev, whatsappConfirm: '' }));
                                }
                              }}
                            />
                            <span>I confirm these order details and mobile number are correct.</span>
                          </label>
                          {errors.whatsappConfirm && (
                            <span className="field-err" role="alert">{errors.whatsappConfirm}</span>
                          )}
                        </div>
                        <button
                          type="button"
                          aria-disabled={!whatsappConfirmed || waSending}
                          disabled={waSending}
                          className={`btn btn-primary pay-now-btn ${!whatsappConfirmed ? 'is-disabled' : ''}`}
                          onClick={() => void handleSendWhatsApp()}
                        >
                          {waSending ? 'Preparing reference…' : t('co.wa.send', { total: formatINR(effectiveTotalPaise) })}
                        </button>
                        {orderError && (
                          <p className="field-err checkout-order-error" role="alert">
                            {orderError}
                          </p>
                        )}
                        <p className="checkout-legal-note">
                          {t('co.wa.note')} {t('co.legal')} <Link to="/terms">{t('co.terms')}</Link> ·{' '}
                          <Link to="/refunds">{t('co.refunds')}</Link> · <Link to="/privacy">{t('co.privacy')}</Link>
                        </p>
                      </>
                    ) : (
                      <p className="checkout-closed-note" role="status">
                        {t('co.closed')}
                      </p>
                    )}
                  </>
                )}
              </div>
            )}
          </section>
        </div>

        {/* Right Column: Sticky Order Summary */}
        <aside className="checkout-summary-col">
          <div className="order-summary-box">
            <h3 className="summary-title">{t('co.summary')}</h3>

            <div className="summary-items-list">
              {cart.map((item) => (
                <div key={item.id} className="summary-item-row">
                  <div className="summary-item-main">
                    <span className="summary-item-qty">{item.quantity}×</span>
                    <span className="summary-item-name">{item.name} ({item.size})</span>
                  </div>
                  <span className="summary-item-price">
                    {formatINR(item.pricePaise * item.quantity)}
                  </span>
                </div>
              ))}
            </div>

            <div className="summary-math-table">
              <div className="math-row">
                <span>{t('co.delivery')}</span>
                <span>{t('co.free')}</span>
              </div>

              <div className="math-total-row">
                <span>{t('bag.total')}</span>
                <span className="total-amount">{formatINR(effectiveTotalPaise)}</span>
              </div>
            </div>
          </div>
        </aside>
      </div>
    </div>
  );
}
