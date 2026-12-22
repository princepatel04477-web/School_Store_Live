import { formatINR } from '../utils/formatINR';
import type { CartItem } from '../store/storeState';

/**
 * Guest WhatsApp hand-off: PII (student name, parent mobile, delivery address)
 * is stored server-side behind a short-lived opaque reference code so it never
 * appears in wa.me URL query parameters or browser/proxy logs.
 */
export interface WhatsAppOrder {
  reference: string;
  schoolName?: string;
  deliveryType: 'HOME' | 'SCHOOL';
  items: CartItem[];
  totalPaise: number;
}

export function buildOrderMessage(order: WhatsAppOrder): string {
  const lines = [
    `New uniform order ${order.reference}`,
    '',
    order.schoolName ? `School: ${order.schoolName}` : null,
    ...order.items.map(
      (item) =>
        `${item.quantity} x ${item.name}${item.size ? ` (size ${item.size})` : ''} = ${formatINR(item.pricePaise * item.quantity)}`,
    ),
    '',
    `Total: ${formatINR(order.totalPaise)}`,
    order.deliveryType === 'HOME' ? 'Delivery: Home delivery' : 'Delivery: Collect at school',
    'Payment: cash on delivery',
    `Staff: resolve reference ${order.reference} in SchoolStore portal for customer details.`,
  ];
  return lines.filter((line) => line !== null).join('\n');
}

export function whatsappOrderUrl(whatsappNumber: string, message: string): string {
  return `https://wa.me/${whatsappNumber}?text=${encodeURIComponent(message)}`;
}
