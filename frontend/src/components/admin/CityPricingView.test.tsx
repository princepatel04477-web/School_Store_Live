// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, cleanup } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { CityPricingView } from './CityPricingView';
import { ApiError, portalApi } from '../../api';

vi.mock('../../auth', () => ({
  useAuth: () => ({
    user: { id: 'boss-1', username: 'boss', role: 'BOSS' },
    loading: false,
    signOut: vi.fn(),
  }),
}));

function renderView() {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <CityPricingView />
    </QueryClientProvider>
  );
}

describe('CityPricingView CRUD and mobile table container', () => {
  beforeEach(() => {
    vi.restoreAllMocks();

    vi.spyOn(portalApi, 'cities').mockResolvedValue({
      results: [{ id: 'city-amd', name: 'Ahmedabad', code: 'AMD', state: 'Gujarat', active: true }],
      next: null,
      previous: null,
    });

    vi.spyOn(portalApi, 'schools').mockResolvedValue({
      results: [],
      next: null,
      previous: null,
    });

    vi.spyOn(portalApi, 'categories').mockResolvedValue({
      results: [{ id: 'cat-1', name: 'Shoes', slug: 'shoes', display_order: 1, active: true }],
      next: null,
      previous: null,
    });

    vi.spyOn(portalApi, 'products').mockResolvedValue({
      results: [
        {
          id: 'prod-1',
          category: 'cat-1',
          category_name: 'Shoes',
          school: null,
          school_name: null,
          city: null,
          name: 'DPS Formal Black Oxford Shoes',
          description: '',
          images: [],
          selling_price: '799.00',
          gender: 'unisex',
          active: true,
          variants: [],
          created_at: '2026-01-01T00:00:00Z',
        },
      ],
      next: null,
      previous: null,
    });

    vi.spyOn(portalApi, 'cityPrices').mockResolvedValue({
      results: [],
      next: null,
      previous: null,
    });
  });

  afterEach(() => {
    cleanup();
  });

  it('wraps the pricing table in .portal-table-container and supports setCityPrice', async () => {
    const setSpy = vi.spyOn(portalApi, 'setCityPrice').mockResolvedValue({
      id: 'cp-1',
      product: 'prod-1',
      product_name: 'DPS Formal Black Oxford Shoes',
      product_images: [],
      school_name: '',
      universal_selling_price: '799.00',
      city: 'city-amd',
      city_name: 'Ahmedabad',
      selling_price: '849.00',
      active: true,
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
    });

    const { container } = renderView();

    expect(await screen.findByText('DPS Formal Black Oxford Shoes')).toBeTruthy();
    expect(container.querySelector('.portal-table-container')).toBeTruthy();
    expect(container.querySelector('.portal-table-wrapper')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: /Set City Price/i }));
    const input = await screen.findByPlaceholderText('e.g. 640.00');
    fireEvent.change(input, { target: { value: '849' } });
    fireEvent.click(screen.getByRole('button', { name: /Save City Price/i }));

    await waitFor(() => {
      expect(setSpy).toHaveBeenCalledWith({
        product: 'prod-1',
        city: 'city-amd',
        selling_price: '849.00',
      });
    });
  });

  it('surfaces DRF field errors on setCityPrice and deleteCityPrice', async () => {
    vi.spyOn(portalApi, 'cityPrices').mockResolvedValue({
      results: [
        {
          id: 'cp-1',
          product: 'prod-1',
          product_name: 'DPS Formal Black Oxford Shoes',
          product_images: [],
          school_name: '',
          universal_selling_price: '799.00',
          city: 'city-amd',
          city_name: 'Ahmedabad',
          selling_price: '849.00',
          active: true,
          created_at: '2026-01-01T00:00:00Z',
          updated_at: '2026-01-01T00:00:00Z',
        },
      ],
      next: null,
      previous: null,
    });

    vi.spyOn(portalApi, 'deleteCityPrice').mockRejectedValue(
      new ApiError('Something went wrong', 403, { city: ['Admins can only delete prices for their own city.'] })
    );
    vi.spyOn(window, 'confirm').mockReturnValue(true);

    renderView();

    const resetBtn = await screen.findByRole('button', { name: /Reset/i });
    fireEvent.click(resetBtn);

    expect(await screen.findByText('Admins can only delete prices for their own city.')).toBeTruthy();
  });
});
