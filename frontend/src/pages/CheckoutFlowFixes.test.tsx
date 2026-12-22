// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, cleanup } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { CheckoutPage } from './CheckoutPage';
import { siteConfig } from '../siteConfig';
import { orderApi, type Order, type ParentChild, type PaymentStartResponse } from '../api';
import contract from '../test/fixtures/payment-contract.json';
import * as placeOrderService from '../services/placeOrder';
import * as paymentAdapter from '../services/paymentAdapter';

let mockUser: {
  id?: string;
  username?: string;
  role: 'PARENT';
  phone?: string;
  first_name?: string;
  last_name?: string;
} | null = null;

let mockSchoolsState: {
  data: { id: string; name: string; homeDelivery: boolean; schoolPickup: boolean }[];
  isLoading: boolean;
  isError: boolean;
  refetch: ReturnType<typeof vi.fn>;
} = {
  data: [{ id: 'school-1', name: 'DPS Surat', homeDelivery: true, schoolPickup: true }],
  isLoading: false,
  isError: false,
  refetch: vi.fn(),
};

const mockCart = [
  {
    id: 'cart-1',
    productId: 'prod-1',
    variantId: 'var-1',
    name: 'School Shirt',
    category: 'Uniform',
    size: '32',
    pricePaise: 50000,
    quantity: 1,
  },
];

vi.mock('../store/storeState', () => ({
  useStoreState: () => ({
    cart: mockCart,
    subtotalPaise: 50000,
    clearCart: vi.fn(),
    selection: { schoolId: 'school-1', schoolName: 'DPS Surat', cityName: 'Surat', gradeName: 'Class 5', gender: 'boy' },
  }),
}));

vi.mock('../auth', () => ({
  useAuth: () => ({ user: mockUser }),
}));

vi.mock('../data/catalog', () => ({
  useStoreSchools: () => mockSchoolsState,
}));

vi.mock('../components/parent/ParentSignInSheet', () => ({
  ParentSignInSheet: ({ open, onDone }: { open: boolean; onDone: (c: ParentChild | null) => void }) => {
    if (!open) return null;
    return (
      <div data-testid="sign-in-sheet">
        <button
          type="button"
          onClick={() =>
            onDone({
              id: 'student-1',
              name: 'Aarav Patel',
              gr_number: 'GR-1042',
              class_name: '5',
              section: 'A',
              gender: 'Male',
              school: 'school-1',
              school_name: 'DPS Surat',
              school_code: 'DPS',
              active: true,
            })
          }
        >
          Select Child
        </button>
      </div>
    );
  },
}));

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <CheckoutPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe('CheckoutPage phase 1 & 3 fixes', () => {
  const originalWhatsapp = siteConfig.whatsappNumber;

  beforeEach(() => {
    vi.clearAllMocks();
    siteConfig.whatsappNumber = '919825012345';
    mockUser = null;
    mockSchoolsState = {
      data: [{ id: 'school-1', name: 'DPS Surat', homeDelivery: true, schoolPickup: true }],
      isLoading: false,
      isError: false,
      refetch: vi.fn(),
    };
  });

  afterEach(() => {
    siteConfig.whatsappNumber = originalWhatsapp;
    cleanup();
  });

  it('replaces guest contact phone with verified account phone and resets child when identity changes', async () => {
    const view = renderPage();

    // Guest enters WhatsApp contact details
    fireEvent.click(screen.getByRole('button', { name: /Order on WhatsApp instead/i }));
    fireEvent.change(screen.getByLabelText('Your name'), { target: { value: 'Guest Name' } });
    fireEvent.change(screen.getByLabelText('Mobile number'), { target: { value: '+91 98111 22222' } });

    // Parent signs in as Account 1
    mockUser = { id: 'u1', username: 'p1', role: 'PARENT', phone: '+919876543210', first_name: 'Ramesh', last_name: 'Patel' };
    view.rerender(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter>
          <CheckoutPage />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    // Choose a child on Account 1
    fireEvent.click(screen.getByRole('button', { name: 'Choose your child' }));
    fireEvent.click(screen.getByText('Select Child'));
    expect(screen.getByText('Aarav Patel')).toBeDefined();
    expect(screen.getByText(/98765 43210/)).toBeDefined();
    expect((screen.getByLabelText('Your name') as HTMLInputElement).value).toBe('Ramesh Patel');

    // Account changes to Account 2 -> previously selected child must reset and phone updates
    mockUser = { id: 'u2', username: 'p2', role: 'PARENT', phone: '9988776655', first_name: 'Sita', last_name: 'Shah' };
    view.rerender(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter>
          <CheckoutPage />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(screen.queryByText('Aarav Patel')).toBeNull();
    expect(screen.getByRole('button', { name: 'Choose your child' })).toBeDefined();
    expect((screen.getByLabelText('Your name') as HTMLInputElement).value).toBe('Sita Shah');
  });

  it('supports pasted +91 phone numbers without silent truncation and gates WhatsApp on confirmation', async () => {
    renderPage();

    fireEvent.click(screen.getByRole('button', { name: /Order on WhatsApp instead/i }));
    fireEvent.change(screen.getByLabelText('Your name'), { target: { value: 'Meera Patel' } });
    fireEvent.change(screen.getByLabelText('Mobile number'), { target: { value: '+91 98200 11223' } });
    fireEvent.change(screen.getByLabelText(/Child/i), { target: { value: 'Diya Patel' } });
    fireEvent.change(screen.getByLabelText('Class'), { target: { value: 'Class 5' } });
    fireEvent.click(screen.getByRole('button', { name: 'Next' }));

    await screen.findByRole('heading', { name: 'Delivery' });
    fireEvent.change(screen.getByLabelText('PIN code'), { target: { value: '395007' } });
    fireEvent.change(screen.getByLabelText('House and society'), { target: { value: '204 Lakeview' } });
    fireEvent.click(screen.getByRole('button', { name: 'Next' }));

    const preview = await screen.findByTestId('whatsapp-preview');
    expect(preview.textContent).toContain('+91 98200 11223');

    // Clicking Send before confirming recipient details shows reminder and does not leave page
    const sendBtn = screen.getByText(/Send order on WhatsApp/i);
    expect(sendBtn.getAttribute('aria-disabled')).toBe('true');
    fireEvent.click(sendBtn);
    expect(await screen.findByText(/Please confirm your order details/i)).toBeDefined();

    // Confirm and verify clicking Send creates an opaque server reference and opens wa.me without PII
    const apiMod = await import('../api');
    vi.spyOn(apiMod, 'createWhatsAppReference').mockResolvedValue({
      reference: 'WA-TESTREF1',
      expires_at: '2026-12-19T10:00:00Z',
    });
    const openSpy = vi.spyOn(window, 'open').mockImplementation(() => null);

    fireEvent.click(screen.getByLabelText(/I confirm these order details/i));
    expect(sendBtn.getAttribute('aria-disabled')).toBe('false');
    fireEvent.click(sendBtn);

    await waitFor(() => {
      expect(openSpy).toHaveBeenCalledTimes(1);
    });
    const openedUrl = String(openSpy.mock.calls[0][0]);
    expect(openedUrl).toContain('https://wa.me/919825012345');
    expect(openedUrl).toContain('WA-TESTREF1');
    expect(openedUrl).not.toContain('Diya');
    expect(openedUrl).not.toContain('98200');
    expect(openedUrl).not.toContain('Lakeview');
  });

  it('rejects overlong phone numbers instead of silently truncating', () => {
    renderPage();
    fireEvent.click(screen.getByRole('button', { name: /Order on WhatsApp instead/i }));
    fireEvent.change(screen.getByLabelText('Your name'), { target: { value: 'Meera Patel' } });
    fireEvent.change(screen.getByLabelText('Mobile number'), { target: { value: '982001122399' } });
    fireEvent.change(screen.getByLabelText(/Child/i), { target: { value: 'Diya Patel' } });
    fireEvent.change(screen.getByLabelText('Class'), { target: { value: 'Class 5' } });
    fireEvent.click(screen.getByRole('button', { name: 'Next' }));

    expect(screen.getByText('Write a 10-digit mobile number')).toBeDefined();
  });

  it('enforces school delivery restrictions and shows retry when delivery settings fail to load', async () => {
    mockSchoolsState = {
      data: [],
      isLoading: false,
      isError: true,
      refetch: vi.fn(),
    };
    renderPage();

    fireEvent.click(screen.getByRole('button', { name: /Order on WhatsApp instead/i }));
    fireEvent.change(screen.getByLabelText('Your name'), { target: { value: 'Meera Patel' } });
    fireEvent.change(screen.getByLabelText('Mobile number'), { target: { value: '9820011223' } });
    fireEvent.change(screen.getByLabelText(/Child/i), { target: { value: 'Diya Patel' } });
    fireEvent.change(screen.getByLabelText('Class'), { target: { value: 'Class 5' } });
    fireEvent.click(screen.getByRole('button', { name: 'Next' }));

    expect(await screen.findByText(/Could not load delivery options for this school/i)).toBeDefined();
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(mockSchoolsState.refetch).toHaveBeenCalledTimes(1);
    expect((screen.getByRole('button', { name: 'Next' }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('offers Pay now and Cash on delivery actions when Razorpay is dismissed (NOT_PAID)', async () => {
    mockUser = { id: 'u1', username: 'p1', role: 'PARENT', phone: '9876543210', first_name: 'Ramesh', last_name: 'Patel' };
    vi.spyOn(orderApi, 'quote').mockResolvedValueOnce({
      lines: [],
      subtotal: '500.00',
      total: '500.00',
      total_paise: 50000,
      currency: 'INR',
      payment_methods: ['ONLINE', 'COD'],
      reservation_minutes: 15,
    });
    const detail = contract.states.NOT_PAID.detail as Order;
    vi.spyOn(placeOrderService, 'submitOrder').mockResolvedValueOnce({
      ...detail,
      total: String(detail.total),
      fulfillment_type: detail.fulfillment_type!,
    });
    vi.spyOn(orderApi, 'payment').mockResolvedValueOnce({
      ...(contract.start as PaymentStartResponse),
      hold_expires_at: new Date(Date.now() + 900_000).toISOString(),
    });
    vi.spyOn(paymentAdapter, 'loadRazorpay').mockResolvedValue(true);
    vi.spyOn(paymentAdapter, 'openRazorpayCheckout').mockImplementation((options) => {
      options.modal?.ondismiss?.();
    });
    vi.spyOn(orderApi, 'reconcilePayment').mockResolvedValueOnce({
      checked: true,
      retry_after_seconds: 5,
      payment_view: contract.states.NOT_PAID.detail.payment_view as Order['payment_view'],
    });

    renderPage();
    fireEvent.click(screen.getByRole('button', { name: 'Choose your child' }));
    fireEvent.click(screen.getByText('Select Child'));
    fireEvent.click(screen.getByRole('button', { name: 'Next' }));
    await screen.findByRole('heading', { name: 'Delivery' });
    fireEvent.change(screen.getByLabelText('PIN code'), { target: { value: '395007' } });
    fireEvent.change(screen.getByLabelText('House and society'), { target: { value: '101 Sunrise' } });
    fireEvent.click(screen.getByRole('button', { name: 'Next' }));

    fireEvent.click(await screen.findByRole('button', { name: /Pay now/i }));
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /Pay cash on delivery instead/i })).toBeDefined();
    });
  });
});
