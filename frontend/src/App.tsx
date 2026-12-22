import { ParentSignInSheet } from './components/parent/ParentSignInSheet';
import { PaymentReturnNotice } from './components/PaymentReturnNotice';
import { lazy, Suspense, useEffect, useRef, useState, type ReactNode } from 'react';
import { Navigate, useNavigate, Route, Routes, Link, useLocation } from 'react-router-dom';
import { useAuth } from './auth';
import { Header } from './components/Header';
import { Footer } from './components/Footer';
import { ErrorBoundary } from './components/ErrorBoundary';
import { PageTransition } from './motion/PageTransition';
import { useSchoolTheme } from './theme/schoolTheme';
import { hasChosenLanguage, useLang } from './i18n';
import { LanguageChooser } from './components/LanguageChooser';
import { WelcomePopup } from './components/WelcomePopup';
import { PageSkeleton } from './components/ui/Skeleton';

// Lazy Loaded Components
const BagDrawer = lazy(() =>
  import('./components/cart/BagDrawer').then((m) => ({ default: m.BagDrawer }))
);

// Lazy Loaded Pages
const SchoolSearchSheet = lazy(() =>
  import('./components/school/SchoolSearchSheet').then((m) => ({ default: m.SchoolSearchSheet }))
);
const HomePage = lazy(() =>
  import('./pages/HomePage').then((m) => ({ default: m.HomePage }))
);
const SelectionFlowPage = lazy(() =>
  import('./pages/SelectionFlowPage').then((m) => ({ default: m.SelectionFlowPage }))
);
const CheckoutPage = lazy(() =>
  import('./pages/CheckoutPage').then((m) => ({ default: m.CheckoutPage }))
);
const AboutPage = lazy(() =>
  import('./pages/AboutPage').then((m) => ({ default: m.AboutPage }))
);
const AccountPage = lazy(() =>
  import('./pages/AccountPage').then((m) => ({ default: m.AccountPage }))
);
const Login = lazy(() => import('./pages/Login'));
const Parent = lazy(() => import('./pages/Parent'));
const TeacherLogin = lazy(() => import('./pages/TeacherLogin'));
const Teacher = lazy(() => import('./pages/Teacher'));
const SchoolAdmin = lazy(() => import('./pages/SchoolAdmin'));
const SchoolPartnerLogin = lazy(() => import('./pages/SchoolPartnerLogin'));
const SchoolPartnerPortal = lazy(() => import('./pages/SchoolPartnerPortal'));
const StateAdmin = lazy(() => import('./pages/StateAdmin'));
const BossPanel = lazy(() => import('./pages/BossPanel'));
const Retailer = lazy(() => import('./pages/Retailer'));
const AdminPortal = lazy(() => import('./pages/AdminPortal'));
const IdOffice = lazy(() => import('./pages/IdOffice'));

const OrdersTab = lazy(() =>
  import('./pages/native/OrdersTab').then((m) => ({ default: m.OrdersTab }))
);
const MeasureTab = lazy(() =>
  import('./pages/native/MeasureTab').then((m) => ({ default: m.MeasureTab }))
);
const ProfileTab = lazy(() =>
  import('./pages/native/ProfileTab').then((m) => ({ default: m.ProfileTab }))
);

import { ComingSoonPage, NotFoundPage } from './pages/InfoPages';
import { PrivacyPage, TermsPage, RefundPage } from './pages/LegalPages';
import { isNativeApp } from './native/nativePlatform';
import { hideSplashScreen } from './native/splash';
import { openExternalUrl } from './native/externalLinks';
import { NativeNavigation } from './components/native/NativeNavigation';
import { useStoreState } from './store/storeState';
import { checkAppVersion } from './native/appVersion';
import { UpdatePrompt } from './components/native/UpdatePrompt';
import { initPushNotifications } from './native/push';
import { OfflineBanner } from './components/native/OfflineBanner';
import { OfflineScreen } from './components/native/OfflineScreen';
import { useNetworkStatus } from './native/network';

export const homeFor = (role?: string, cityId?: string | null) =>
  role === 'BOSS'
    ? '/boss'
    : role === 'PARENT'
    ? '/account'
    : role === 'TEACHER'
    ? '/teacher'
    : role === 'SCHOOL_PARTNER'
    ? '/school/dashboard'
    : role === 'ADMIN'
    ? (cityId ? '/state' : '/portal')
    : role === 'RETAILER'
    ? '/retailer'
    : role === 'ID_OFFICE'
    ? '/id-office'
    : '/school';

// The tracking link in a confirmation email opens its request after sign-in.
const RETURN_KEY = 'open-after-sign-in';
const REQUEST_LINK = /^\/(id-office|boss\/id-office|teacher\/cards)\/request\/[\w-]+$/;

function Guard({ children, roles, parentOtp }: { children: ReactNode; roles?: string[]; parentOtp?: boolean }) {
  const { user, loading } = useAuth();
  const navigate = useNavigate();
  const { pathname } = useLocation();
  const wasSignedIn = useRef(false);
  useEffect(() => {
    if (loading) return;
    try {
      if (user) {
        wasSignedIn.current = true;
        const target = sessionStorage.getItem(RETURN_KEY);
        if (target) {
          sessionStorage.removeItem(RETURN_KEY);
          if (REQUEST_LINK.test(target)) navigate(target, { replace: true });
        }
      } else if (!wasSignedIn.current && REQUEST_LINK.test(pathname)) {
        sessionStorage.setItem(RETURN_KEY, pathname);
      }
    } catch { /* storage blocked: sign-in just opens the home page */ }
  }, [user, loading, pathname, navigate]);
  if (loading) return <div className="splash">Loading your store…</div>;
  if (!user && parentOtp) {
    const goHome = () => navigate('/', { replace: true });
    return <ParentSignInSheet open onClose={goHome} onDone={() => {}} />;
  }
  if (!user) return <Navigate to="/login" replace />;
  if (roles && !roles.includes(user.role)) return <Navigate to={homeFor(user.role, user.city)} replace />;
  return <>{children}</>;
}

import { SmoothScroll, scrollPageTo } from './motion/SmoothScroll';

export default function App() {
  const [bagOpen, setBagOpen] = useState(false);
  const [searchOpen, setSearchOpen] = useState(false);
  const location = useLocation();
  const navigate = useNavigate();

  const isPortal =
    location.pathname.startsWith('/boss') ||
    location.pathname.startsWith('/state') ||
    location.pathname.startsWith('/school') ||
    location.pathname.startsWith('/teacher') ||
    location.pathname.startsWith('/retailer') ||
    location.pathname.startsWith('/portal') ||
    location.pathname.startsWith('/id-office') ||
    location.pathname.startsWith('/parent') ||
    location.pathname.startsWith('/login');

  const isHome = location.pathname === '/';
  const isAbout = location.pathname === '/about';
  const isAccount = location.pathname === '/account';

  // The whole store wears the emerald theme; a school's own colour stays on its crest
  // instead of re-tinting every page. Pass !isPortal here to bring school tints back.
  useSchoolTheme(false);

  const [updateRequired, setUpdateRequired] = useState<{ url: string; version: string } | null>(null);
  const network = useNetworkStatus();
  const [offlineEmpty, setOfflineEmpty] = useState(false);

  useEffect(() => {
    if (!network.connected) {
      const hasSelection = Boolean(localStorage.getItem('schoolstore_active_selection'));
      const hasCart = Boolean(localStorage.getItem('schoolstore_cart'));
      const hasCatalogueCache = Boolean(localStorage.getItem('schoolstore_offline_query_cache_v1'));
      if (!hasSelection && !hasCart && !hasCatalogueCache) {
        setOfflineEmpty(true);
      }
    } else {
      setOfflineEmpty(false);
    }
  }, [network.connected]);

  useEffect(() => {
    hideSplashScreen();
    if (isNativeApp()) {
      initPushNotifications((orderId) => {
        navigate(`/parent?order=${orderId}`);
      });
      checkAppVersion().then((res) => {
        if (res.forceUpdate) {
          setUpdateRequired({ url: res.updateUrl, version: res.latestVersion });
        }
      });
    }
  }, [navigate]);

  useEffect(() => {
    if (!isNativeApp()) return;
    const handleClick = (e: MouseEvent) => {
      const target = (e.target as HTMLElement).closest('a');
      if (!target) return;
      const href = target.getAttribute('href');
      if (!href) return;
      const isExternal =
        target.target === '_blank' ||
        href.startsWith('http://') ||
        href.startsWith('https://') ||
        href.startsWith('tel:') ||
        href.startsWith('mailto:') ||
        href.startsWith('whatsapp:');
      if (isExternal) {
        if (href.startsWith(window.location.origin) && !target.target) return;
        e.preventDefault();
        openExternalUrl(href);
      }
    };
    document.addEventListener('click', handleClick);
    return () => document.removeEventListener('click', handleClick);
  }, []);

  // The store starts in English. Parents switch from the language link in the
  // top bar or the menu; the chooser only opens when they ask for it.
  const { hasChosen, setLang } = useLang();
  const [langOpen, setLangOpen] = useState(false);
  useEffect(() => {
    if (!hasChosenLanguage()) setLang('en');
  }, [setLang]);
  const closeLanguage = () => setLangOpen(false);

  const isNative = isNativeApp();
  const { totalCount } = useStoreState();

  const { user: session, loading: checking } = useAuth();
  const embedded = document.documentElement.dataset.mobile;
  const login = ['/login','/school/login','/teacher/login'].includes(location.pathname);
  const parent = embedded === 'gate' && session?.role === 'PARENT';
  useEffect(() => {
    if (!embedded || checking) return;
    const channel = (window as any).SchoolStoreSession;
    if (parent) channel?.postMessage('parent');
    else if (!session && embedded !== 'gate') channel?.postMessage('signedOut');
  }, [embedded, checking, parent, session]);
  if (embedded) {
    if (checking || parent || (!session && embedded !== 'gate')) return <div role="status">Checking sign-in…</div>;
    if (!session && !login) return <Navigate replace to="/login" />;
    if (session?.role === 'SCHOOL_PARTNER' && session.must_change_password) {
      if (location.pathname !== '/school/login') return <Navigate replace to="/school/login" />;
    } else if (session && login && embedded === 'gate') return <Navigate replace to={homeFor(session.role,session.city)} />;
  }

  if (offlineEmpty) {
    return <OfflineScreen onRetry={() => window.location.reload()} />;
  }

  return (
    <ErrorBoundary>
      <SmoothScroll>
        <div className={`store-application-root ${isNative ? 'is-native-shell' : ''}`}>
        <OfflineBanner />
        {/* Render Native Navigation (Top Bar and Bottom Tab Bar) when in native app */}
        {isNative && (
          <NativeNavigation
            onOpenBag={() => setBagOpen(true)}
            bagCount={totalCount}
          />
        )}

        {/* Global Header for the website (home, about and account have their own emerald headers; the app has its own bars) */}
        {!isPortal && !isHome && !isAbout && !isAccount && !isNative && (
          <Header
            onOpenBag={() => setBagOpen(true)}
            onOpenLanguage={() => setLangOpen(true)}
            onOpenSearch={() => {
              // Phones, and pages without the home search: the full-screen search sheet
              const input = document.querySelector('.emerald-search-input, .hero-search-input') as HTMLInputElement | null;
              if (!input || window.matchMedia('(max-width: 639px)').matches) return setSearchOpen(true);
              scrollPageTo(0, true);
              input.focus();
            }}
          />
        )}

        <PageTransition>
          <Suspense fallback={<PageSkeleton />}>
            <Routes>
              {/* Public Storefront Routes */}
              <Route
                path="/"
                element={
                  <>
                  <PaymentReturnNotice />
                  <HomePage
                    onOpenBag={() => setBagOpen(true)}
                    onOpenLanguage={() => setLangOpen(true)}
                  />
                  </>
                }
              />
              <Route
                path="/shop"
                element={<SelectionFlowPage onOpenBag={() => setBagOpen(true)} />}
              />
              <Route
                path="/flow"
                element={<SelectionFlowPage onOpenBag={() => setBagOpen(true)} />}
              />
              <Route path="/checkout" element={<CheckoutPage />} />
              <Route
                path="/account"
                element={
                  <AccountPage
                    onOpenBag={() => setBagOpen(true)}
                    onOpenLanguage={() => setLangOpen(true)}
                  />
                }
              />

              {/* Native App Main Tabs & Quick Navigation */}
              <Route path="/orders" element={<OrdersTab />} />
              <Route path="/measure" element={<MeasureTab />} />
              <Route path="/profile" element={<ProfileTab />} />

              {/* Informational pages */}
              <Route
                path="/about"
                element={
                  <AboutPage
                    onOpenBag={() => setBagOpen(true)}
                    onOpenLanguage={() => setLangOpen(true)}
                  />
                }
              />
              <Route path="/for-schools" element={<ComingSoonPage title="For Partner Schools" />} />
              <Route path="/contact" element={<ComingSoonPage title="Contact Us" />} />
              <Route path="/help" element={<ComingSoonPage title="Help & FAQs" />} />
              <Route path="/size-guide" element={<ComingSoonPage title="Size Guide" />} />
              <Route path="/privacy" element={<PrivacyPage />} />
              <Route path="/terms" element={<TermsPage />} />
              <Route path="/refunds" element={<RefundPage />} />

              {/* Protected Management / Portal Routes */}
              <Route path="/login" element={<Login />} />
              <Route path="/teacher/login" element={<TeacherLogin />} />
              <Route path="/city/*" element={<Navigate replace to="/state" />} />
              <Route path="/school/login" element={<SchoolPartnerLogin />} />
              <Route path="/school/dashboard/*" element={<Guard roles={['SCHOOL_PARTNER']}><SchoolPartnerPortal /></Guard>} />
              <Route path="/boss/*" element={<Guard roles={['BOSS']}><BossPanel /></Guard>} />
              <Route path="/state/*" element={<Guard roles={['ADMIN', 'BOSS']}><StateAdmin /></Guard>} />
              <Route path="/school/*" element={<Guard roles={['SCHOOL_ADMIN', 'ADMIN', 'BOSS']}><SchoolAdmin /></Guard>} />
              <Route path="/parent/*" element={<Guard roles={['PARENT']} parentOtp><Parent /></Guard>} />
              <Route path="/teacher/*" element={<Guard roles={['TEACHER', 'SCHOOL_ADMIN']}><Teacher /></Guard>} />
              <Route path="/retailer/*" element={<Guard roles={['RETAILER']}><Retailer /></Guard>} />
              <Route path="/id-office/*" element={<Guard roles={['ID_OFFICE', 'BOSS']}><IdOffice /></Guard>} />
              <Route path="/portal/*" element={<Guard roles={['BOSS', 'ADMIN']}><AdminPortal /></Guard>} />

              {/* Fallback 404 */}
              <Route path="*" element={<NotFoundPage />} />
            </Routes>
          </Suspense>
        </PageTransition>

        {/* Global Footer for storefront when NOT native app */}
        {!isPortal && !isNative && <Footer />}

        {!isPortal && <LanguageChooser open={langOpen} onClose={closeLanguage} />}
        {!isPortal && <WelcomePopup blocked={langOpen || !hasChosen} skip={location.pathname !== '/'} />}

        {searchOpen && (
          <Suspense fallback={null}>
            <SchoolSearchSheet onClose={() => setSearchOpen(false)} />
          </Suspense>
        )}

        {/* Global Bag Drawer (code-split) */}
        <Suspense fallback={null}>
          <BagDrawer isOpen={bagOpen} onClose={() => setBagOpen(false)} />
        </Suspense>

        {/* Blocking Update Prompt for Native App */}
        {updateRequired && (
          <UpdatePrompt
            updateUrl={updateRequired.url}
            latestVersion={updateRequired.version}
          />
        )}
      </div>
      </SmoothScroll>
    </ErrorBoundary>
  );
}

export function Shell({ children, title }: { children: ReactNode; title: string }) {
  const { user, signOut } = useAuth();
  const home = homeFor(user?.role, user?.city);
  const isNative = isNativeApp();

  return (
    <div className="app">
      {!isNative && (
        <header>
          <Link to={home} className="brand">
            <span className="brand-mark">S</span>
            <span>School<span className="ink">Store</span></span>
          </Link>
          <div className="header-right">
            <span className="avatar">{user?.username?.slice(0, 1).toUpperCase()}</span>
            <button className="icon-btn" onClick={signOut} aria-label="Sign out">↗</button>
          </div>
        </header>
      )}
      <main>
        <div className="eyebrow">{user?.role === 'PARENT' ? 'PARENT SPACE' : 'SCHOOL STAFF'}</div>
        <h1>{title}</h1>
        {children}
      </main>
      {!isNative && (
        <nav className="bottom-nav">
          <Link to={home}>⌂<small>Home</small></Link>
          <Link to={user?.role === 'PARENT' ? '/parent/orders' : '/teacher/students'}>
            ▣<small>{user?.role === 'PARENT' ? 'Orders' : 'Students'}</small>
          </Link>
          <Link to="#" onClick={(e) => { e.preventDefault(); signOut(); }}>↗<small>Sign out</small></Link>
        </nav>
      )}
    </div>
  );
}
