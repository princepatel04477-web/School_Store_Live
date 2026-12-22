import { api } from '../api';
import type { CartItem, StoredSelection } from '../store/storeState';

export interface PriceChange {
  item: CartItem;
  oldPricePaise: number;
  newPricePaise: number;
}

export interface StockChange {
  item: CartItem;
  requestedQty: number;
  availableQty: number;
}

export interface CartValidationResult {
  hasChanges: boolean;
  priceChanges: PriceChange[];
  stockChanges: StockChange[];
}

interface ProductVariantItem {
  id: string;
  stock_status?: 'IN_STOCK' | 'LOW_STOCK' | 'OUT_OF_STOCK' | null;
  in_stock?: boolean;
  selling_price?: string;
}

interface ProductCatalogueItem {
  price?: number;
  selling_price?: string;
  variants?: ProductVariantItem[];
}

/**
 * Re-validates cart items against fresh server data before payment.
 * Returns any price changes or stock shortages detected.
 */
export async function revalidateCart(
  cart: CartItem[],
  selection?: StoredSelection | null,
): Promise<CartValidationResult> {
  const result: CartValidationResult = {
    hasChanges: false,
    priceChanges: [],
    stockChanges: [],
  };

  if (!cart || cart.length === 0) {
    return result;
  }

  try {
    const query = new URLSearchParams();
    if (selection?.schoolId && selection?.gradeName && selection?.gender) {
      query.set('school', selection.schoolId);
      query.set('class', selection.gradeName);
      query.set('gender', selection.gender);
      query.set('page_size', '50');
      if (selection.cityId) query.set('city', selection.cityId);
    }
    const endpoint = query.toString() ? `/public/products/?${query.toString()}` : '/public/products/';

    const res = await api<{ results?: ProductCatalogueItem[]; items?: ProductCatalogueItem[] }>(
      endpoint,
    ).catch(() => null);
    const products: ProductCatalogueItem[] =
      res?.results || res?.items || (Array.isArray(res) ? (res as ProductCatalogueItem[]) : []);

    const variantMap = new Map<string, { pricePaise: number; inStock: boolean }>();

    for (const p of products) {
      if (!Array.isArray(p.variants)) continue;
      const productPaise =
        typeof p.price === 'number' && !Number.isNaN(p.price)
          ? Math.round(p.price * 100)
          : Math.round(parseFloat(p.selling_price || '0') * 100);

      for (const v of p.variants) {
        const variantPaise = v.selling_price
          ? Math.round(parseFloat(v.selling_price) * 100)
          : productPaise;
        const inStock =
          v.stock_status !== undefined
            ? v.stock_status === 'IN_STOCK' || v.stock_status === 'LOW_STOCK'
            : v.in_stock !== false;

        variantMap.set(v.id, {
          pricePaise: variantPaise,
          inStock,
        });
      }
    }

    for (const item of cart) {
      const serverVariant = variantMap.get(item.variantId);
      if (serverVariant) {
        if (serverVariant.pricePaise > 0 && serverVariant.pricePaise !== item.pricePaise) {
          result.priceChanges.push({
            item,
            oldPricePaise: item.pricePaise,
            newPricePaise: serverVariant.pricePaise,
          });
          result.hasChanges = true;
        }

        if (!serverVariant.inStock) {
          result.stockChanges.push({
            item,
            requestedQty: item.quantity,
            availableQty: 0,
          });
          result.hasChanges = true;
        }
      }
    }
  } catch {
    // Offline or non-fatal validation failure: order quote/submit enforces final server checks.
  }

  return result;
}
