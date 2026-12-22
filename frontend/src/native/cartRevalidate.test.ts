// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { revalidateCart } from './cartRevalidate';
import type { CartItem, StoredSelection } from '../store/storeState';

const selection: StoredSelection = {
  schoolId: 'school-1',
  schoolName: 'DPS Surat',
  gradeName: 'Class 5',
  gender: 'boy',
  cityId: 'city-1',
};

const item: CartItem = {
  id: 'p1_v1',
  productId: 'p1',
  variantId: 'v1',
  name: 'Summer Shirt',
  category: 'Uniform',
  pricePaise: 50000,
  size: '30',
  quantity: 1,
};

describe('revalidateCart', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('detects price changes and out-of-stock variants from /public/products/', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          results: [
            {
              id: 'p1',
              price: 550,
              variants: [{ id: 'v1', size: '30', stock_status: 'OUT_OF_STOCK' }],
            },
          ],
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    );

    const res = await revalidateCart([item], selection);
    expect(fetchMock).toHaveBeenCalledWith(
      expect.stringContaining('/public/products/?school=school-1&class=Class+5&gender=boy'),
      expect.anything(),
    );
    expect(res.hasChanges).toBe(true);
    expect(res.priceChanges[0].newPricePaise).toBe(55000);
    expect(res.stockChanges[0].availableQty).toBe(0);
  });

  it('treats null stock_status as out of stock', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          results: [
            {
              id: 'p1',
              price: 500,
              variants: [{ id: 'v1', size: '30', stock_status: null }],
            },
          ],
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    );

    const res = await revalidateCart([item], selection);
    expect(res.hasChanges).toBe(true);
    expect(res.stockChanges).toHaveLength(1);
    expect(res.priceChanges).toHaveLength(0);
  });
});
