// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, cleanup, fireEvent, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { BossSettlementManagementView, BossCommissionSettingsView } from './BossCommissionSettlementView';
import { partnersApi, type PartnerFinanceSummary } from '../../api';

const authState = { role: 'BOSS' };
vi.mock('../../auth', () => ({
  useAuth: () => ({ user: { id: 'u1', username: 'boss', role: authState.role }, signOut: vi.fn() }),
}));

const row = {
  school_id: 's1',
  school_name: 'Synthetic Public School',
  school_code: 'SPS',
  city_name: 'Surat',
  total_orders: 3,
  total_units: 7,
  total_sales_paise: 350000,
  commission_earned_paise: 35000,
  commission_paid_paise: 10000,
  pending_commission_paise: 25000,
  last_settlement_date: '2026-12-10',
  settlement_status: 'PARTIAL' as const,
  commission_configured: true,
};

function summary(perms: PartnerFinanceSummary['permissions']): PartnerFinanceSummary {
  return { results: [row], permissions: perms };
}

function wrap(ui: React.ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

describe('Boss commission and payments', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    authState.role = 'BOSS';
    vi.spyOn(partnersApi, 'settlements').mockResolvedValue({ count: 0, next: null, previous: null, results: [] });
    vi.spyOn(partnersApi, 'adminGrants').mockResolvedValue({ results: [] });
  });
  afterEach(cleanup);

  it('shows paise amounts exactly and a readable status', async () => {
    vi.spyOn(partnersApi, 'settlementSummary').mockResolvedValue(summary({ can_manage_commission: true, can_record_settlements: true }));
    wrap(<BossSettlementManagementView />);
    expect((await screen.findAllByText('Synthetic Public School')).length).toBeGreaterThan(0);
    expect(screen.getAllByText('₹250').length).toBeGreaterThan(0);
    expect(screen.getAllByText('₹3,500').length).toBeGreaterThan(0);
    expect(screen.getByText('Partly paid')).toBeTruthy();
  });

  it('hides money forms from an Admin without a grant', async () => {
    authState.role = 'ADMIN';
    vi.spyOn(partnersApi, 'settlementSummary').mockResolvedValue(summary({ can_manage_commission: false, can_record_settlements: false }));
    wrap(<BossSettlementManagementView />);
    await screen.findAllByText('Synthetic Public School');
    expect(screen.queryByText('Record a payment to a school')).toBeNull();
    expect(screen.queryByText('Record a part refund')).toBeNull();
    expect(screen.queryByText('What city Admins may do')).toBeNull();
    expect(screen.getByText(/Only the Boss, or an Admin the Boss has allowed, can record payments/)).toBeTruthy();
  });

  it('refuses more than the pending amount and keeps one key for a retried payment', async () => {
    vi.spyOn(partnersApi, 'settlementSummary').mockResolvedValue(summary({ can_manage_commission: true, can_record_settlements: true }));
    const create = vi.spyOn(partnersApi, 'createSettlement').mockRejectedValueOnce(new Error('Network down')).mockRejectedValueOnce(new Error('Network down'));
    wrap(<BossSettlementManagementView />);
    const form = within((await screen.findByText('Record a payment to a school')).closest('section') as HTMLElement);
    fireEvent.change(form.getByLabelText('School'), { target: { value: 's1' } });
    fireEvent.change(form.getByLabelText('Amount (Rs.)'), { target: { value: '300' } });
    fireEvent.click(screen.getByRole('button', { name: 'Record payment' }));
    expect(await screen.findByText(/more than the/)).toBeTruthy();
    expect(create).not.toHaveBeenCalled();

    fireEvent.change(form.getByLabelText('Amount (Rs.)'), { target: { value: '100' } });
    fireEvent.click(screen.getByRole('button', { name: 'Record payment' }));
    await waitFor(() => expect(create).toHaveBeenCalledTimes(1));
    await screen.findByText('Network down');
    fireEvent.click(screen.getByRole('button', { name: 'Record payment' }));
    await waitFor(() => expect(create).toHaveBeenCalledTimes(2));
    const k1 = (create.mock.calls[0][0] as { idempotency_key: string; amount_paise: number }).idempotency_key;
    const k2 = (create.mock.calls[1][0] as { idempotency_key: string }).idempotency_key;
    expect(k1).toMatch(/^settle-/);
    expect(k1).toBe(k2);
    expect((create.mock.calls[0][0] as { amount_paise: number }).amount_paise).toBe(10000);
  });

  it('shows rules read-only to an Admin without a grant', async () => {
    authState.role = 'ADMIN';
    vi.spyOn(partnersApi, 'settlementSummary').mockResolvedValue(summary({ can_manage_commission: false, can_record_settlements: false }));
    vi.spyOn(partnersApi, 'commissionRules').mockResolvedValue({ count: 0, next: null, previous: null, results: [] });
    wrap(<BossCommissionSettingsView />);
    expect(await screen.findByText(/You can view rules/)).toBeTruthy();
    expect(screen.queryByText('Add a rule')).toBeNull();
  });
});
