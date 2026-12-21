// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, cleanup, fireEvent, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import SchoolPartnerPortal from './SchoolPartnerPortal';
import { SchoolPartnersManager } from '../components/admin/SchoolPartnersManager';
import { partnersApi, portalApi } from '../api';

vi.mock('../auth', () => ({
  useAuth: () => ({
    user: { id: 'sp-1', username: 'SCH-KVSRT-001', role: 'SCHOOL_PARTNER', school_name: 'KV Surat', must_change_password: false },
    signOut: vi.fn(),
    refreshUser: vi.fn(),
  }),
}));

describe('SchoolPartnerPortal & SchoolPartnersManager', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  afterEach(cleanup);

  it('renders dashboard KPIs with Indian currency formatting and real backend data', async () => {
    vi.spyOn(partnersApi, 'dashboard').mockResolvedValue({
      school: { id: 's1', name: 'KV Surat', code: 'KVSRT', city: 'Surat', state: 'Gujarat', logo_url: '', academic_session: '2026-27' },
      period: { date_from: '2026-11-19', date_to: '2026-12-18', preset: '30d' },
      kpis: {
        total_uniforms_sold: 1250,
        total_orders: 485,
        total_net_sales_paise: 87500000,
        period_gross_commission_paise: 8750000,
        period_refund_adjustments_paise: 0,
        period_net_commission_paise: 8750000,
        commission_earned_paise: 8750000,
        commission_paid_paise: 6000000,
        pending_commission_paise: 2750000,
        last_settlement_date: '2026-12-10',
      },
      active_commission_rule: {
        id: 'r1',
        method: 'PERCENTAGE',
        method_label: 'Percentage of Net Eligible Sales',
        default_rate_percent: '10.00',
        fixed_amount_paise: 0,
        effective_from: '2026-04-01',
        effective_to: null,
      },
      last_updated: '2026-12-18T10:00:00Z',
    });
    vi.spyOn(partnersApi, 'analytics').mockResolvedValue({
      period: { date_from: '2026-11-19', date_to: '2026-12-18', preset: '30d' },
      trend: [{ date: '2026-12-01', units: 20, sales_paise: 1000000, commission_paise: 100000 }],
      products: [],
      best_sellers: [{ product_id: 'p1', product_name: 'KV White Shirt', net_quantity_sold: 500, net_sales_paise: 25000000 }],
      classes: [],
      returns: { cancelled_units: 2, returned_units: 1, refunded_amount_paise: 50000, commission_adjustments_paise: -5000 },
    });

    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter initialEntries={['/school/dashboard']}>
          <Routes>
            <Route path="/school/dashboard/*" element={<SchoolPartnerPortal />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    );

    expect(await screen.findByText('1,250 units')).toBeDefined();
    expect(screen.getByText('485 orders')).toBeDefined();
    expect(screen.getByText(/8,75,000/)).toBeDefined();
    expect(screen.queryByText(/87,500/)).toBeNull();
    expect(screen.queryByText(/60,000/)).toBeNull();
    expect(screen.queryByText(/27,500/)).toBeNull();
  });

  it('allows Boss/Admin to create a school partner account and displays one-time credentials', async () => {
    vi.spyOn(portalApi, 'cities').mockResolvedValue({ count: 0, results: [] } as never);
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    queryClient.setQueryData(['store', 'schools'], [
      { id: 's1', name: 'KV Surat', code: 'KVSRT', cityId: 'c1', city: 'Surat', slug: 'kv-surat', homeDelivery: true, schoolPickup: true },
    ]);
    queryClient.setQueryData(['store', 'states', ''], []);
    queryClient.setQueryData(['store', 'states', 's1'], []);
    vi.spyOn(partnersApi, 'accounts').mockResolvedValue({ count: 0, results: [] } as never);
    vi.spyOn(partnersApi, 'createAccount').mockResolvedValue({
      id: 'pa-1',
      user: 'u-1',
      username: 'SCH-KVSRT-001',
      school: 's1',
      school_name: 'KV Surat',
      school_code: 'KVSRT',
      city_id: 'c1',
      city_name: 'Surat',
      contact_person: 'Dr. Meera Joshi',
      designation: 'Principal',
      mobile: '9876543210',
      email: 'principal@kvsrt.edu.in',
      is_active: true,
      must_change_password: true,
      last_login: null,
      temp_password_expires_at: '2026-12-21T10:00:00Z',
      created_at: '2026-12-18T10:00:00Z',
      temporary_password: 'TempPass#9876',
      setup_token: 'tok-abc',
      credential_expires_at: '2026-12-21T10:00:00Z',
    });

    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <SchoolPartnersManager />
        </MemoryRouter>
      </QueryClientProvider>
    );

    fireEvent.click(await screen.findByRole('button', { name: /\+ Create School Login/i }));
    fireEvent.change(screen.getByLabelText(/School \*/i), { target: { value: 's1' } });
    fireEvent.change(screen.getByLabelText(/Authorized Contact Person/i), { target: { value: 'Dr. Meera Joshi' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create Account' }));

    await waitFor(() => {
      expect(screen.getByText('One-Time School Partner Credentials')).toBeDefined();
      expect(screen.getByText('SCH-KVSRT-001')).toBeDefined();
      expect(screen.getByText('TempPass#9876')).toBeDefined();
    });
  });
});
