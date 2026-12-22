// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, cleanup, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { IdOfficeWorkspace } from './IdOfficeWorkspace';
import { TeacherCards } from '../teacher/TeacherCards';
import { IdCardTemplateEditor, turnPhoto } from './IdCardTemplateEditor';
import { idCardRequests, type IdCardRequestDetail } from './idCardRequests';
import { IdCardRequestView } from './IdCardRequestView';
import { PrintingQueueView } from './PrintingQueueView';
import * as templatesModule from './idCardTemplates';
import { idCardTemplatesApi } from './idCardTemplates';

const mockUser = { current: null as any };
vi.mock('../../auth', () => ({
  useAuth: () => ({ user: mockUser.current, loading: false, signOut: vi.fn() }),
}));

function renderUi(ui: React.ReactElement, initial = '/boss/id-office') {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[initial]}>{ui}</MemoryRouter>
    </QueryClientProvider>,
  );
}

describe('Teachers & ID Office, Forms and Templates', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockUser.current = null;
  });
  afterEach(() => cleanup());

  it('shows all five merged sections in Boss mode', async () => {
    mockUser.current = { id: 'boss-1', username: 'boss', role: 'BOSS' };
    vi.spyOn(idCardRequests, 'list').mockResolvedValue({ results: [], next: null });

    renderUi(
      <Routes>
        <Route path="/boss/id-office/*" element={<IdOfficeWorkspace basePath="/boss/id-office" mode="boss" />} />
      </Routes>,
      '/boss/id-office',
    );

    expect(await screen.findByRole('tab', { name: 'Teachers & Access' })).toBeTruthy();
    expect(screen.getByRole('tab', { name: 'Schools' })).toBeTruthy();
    expect(screen.getByRole('tab', { name: 'ID Card Requests' })).toBeTruthy();
    expect(screen.getByRole('tab', { name: 'Design Templates' })).toBeTruthy();
    expect(screen.getByRole('tab', { name: 'Printing' })).toBeTruthy();
  });

  it('hides global Teachers & Access tab in office-only mode', async () => {
    mockUser.current = { id: 'io-1', username: 'office', role: 'ID_OFFICE' };
    vi.spyOn(idCardRequests, 'list').mockResolvedValue({ results: [], next: null });

    renderUi(
      <Routes>
        <Route path="/id-office/*" element={<IdOfficeWorkspace basePath="/id-office" mode="office" />} />
      </Routes>,
      '/id-office',
    );

    expect(await screen.findByRole('tab', { name: 'ID Card Requests' })).toBeTruthy();
    expect(screen.queryByRole('tab', { name: 'Teachers & Access' })).toBeNull();
  });

  it('TeacherCards displays extended fields, camera/gallery actions and clean preview', async () => {
    const teacher = { id: 't-1', username: '100001', role: 'TEACHER' as const, first_name: 'Ritu', last_name: 'Sharma', phone: '9876543210' };
    mockUser.current = teacher;
    vi.spyOn(idCardRequests, 'list').mockResolvedValue({ results: [], next: null });

    renderUi(<TeacherCards user={teacher} school="sch-1" branch="" />, '/teacher/cards');
    fireEvent.click(await screen.findByRole('button', { name: /\+ Add teacher/i }));

    expect(screen.getByRole('button', { name: /Take Photo/i })).toBeTruthy();
    expect(screen.getByRole('button', { name: /Upload Photo/i })).toBeTruthy();
    const qualInput = screen.getByLabelText(/Qualification/i);
    fireEvent.change(qualInput, { target: { value: 'M.Sc., B.Ed.' } });
    fireEvent.change(screen.getByLabelText(/Joining date/i), { target: { value: '2021-06-15' } });
    fireEvent.change(screen.getByLabelText(/Father's name/i), { target: { value: 'Mahesh Sharma' } });

    expect(screen.getByText('Qualification: M.Sc., B.Ed.')).toBeTruthy();
    expect(screen.getByText('Joined: 15/06/2021')).toBeTruthy();
    expect(screen.getByText('Father: Mahesh Sharma')).toBeTruthy();
    // Optional husband field stays hidden when blank
    expect(screen.queryByText(/Husband:/)).toBeNull();
  });

  it('IdCardTemplateEditor shows missing-template state with create draft CTA', async () => {
    vi.spyOn(idCardTemplatesApi, 'fields').mockResolvedValue({
      STUDENT: { fields: [], sample: {} },
      TEACHER: { fields: [], sample: {} },
    });
    vi.spyOn(idCardTemplatesApi, 'list').mockResolvedValue({ results: [] });

    renderUi(<IdCardTemplateEditor schoolId="sch-1" schoolName="Sunrise School" />, '/id-office/templates');
    expect(await screen.findByText(/No student template configured for Sunrise School/i)).toBeTruthy();
    expect(screen.getByRole('button', { name: /Create draft template/i })).toBeTruthy();
  });

  const request = (over: Partial<IdCardRequestDetail> = {}): IdCardRequestDetail => ({
    id: 'r-1', request_number: 'ID-1', school: 's-1', school_name: 'Alpha School', branch: null, branch_name: null,
    city_name: null, template: 't-1', template_name: 'Design', template_version: 1, sent_by_name: 'Ritu', note: '',
    status: 'NEW', status_label: 'New', office_note: '', print_status: 'READY', print_status_label: 'Ready',
    print_page_count: 4, print_version: 1, print_metadata: { include_back: true, warnings: [] }, has_print_pdf: true,
    student_count: 2, created_at: '2026-12-01T10:00:00Z', updated_at: '2026-12-01T10:00:00Z',
    students: [], status_events: [], notifications: [], print_versions: [], ...over,
  });

  it('downloads the ready requests of one class as A4 sheets', async () => {
    const list = vi.spyOn(idCardRequests, 'list').mockResolvedValue({
      results: [request(), request({ id: 'r-2', request_number: 'ID-2', print_status: 'PENDING', has_print_pdf: false })],
      next: null,
    });
    vi.spyOn(idCardRequests, 'printClasses').mockResolvedValue({ results: [{ class_name: 'Class 1', section: 'B' }] });
    const batch = vi.spyOn(templatesModule, 'downloadBatchPdf').mockResolvedValue({ cards: 2, pages: 2 });
    renderUi(<PrintingQueueView basePath="/id-office" />, '/id-office/printing');

    fireEvent.change(await screen.findByLabelText('Class'), { target: { value: '' } });
    await screen.findByRole('option', { name: 'Class 1 B' });
    fireEvent.change(screen.getByLabelText('Class'), { target: { value: '0' } });
    await waitFor(() => expect(list).toHaveBeenLastCalledWith({ print_queue: '1', class_name: 'Class 1', section: 'B' }));
    fireEvent.click(await screen.findByLabelText('Select all ready (1)'));
    expect((screen.getByLabelText('Select ID-2') as HTMLInputElement).disabled).toBe(true);
    fireEvent.click(screen.getByRole('button', { name: /Download together \(1\)/ }));
    await screen.findByText('Downloaded 2 ID cards on 2 pages.');
    expect(batch).toHaveBeenCalledWith(['r-1'], { layout: 'a4', class_name: 'Class 1', section: 'B' });
  });

  it('asks for a reason before reprinting, and never offers a draft template', async () => {
    vi.spyOn(idCardRequests, 'get').mockResolvedValue(request({ status: 'PRINTING' }));
    const tpl = (id: string, status: string, version: number) => ({ id, status, version, name: 'Design', is_active: status === 'ACTIVE' });
    vi.spyOn(idCardTemplatesApi, 'list').mockResolvedValue({ results: [tpl('t-1', 'ACTIVE', 1), tpl('t-2', 'DRAFT', 2)] as any });
    const generate = vi.spyOn(idCardRequests, 'generatePdf').mockResolvedValue(request({ status: 'PRINTING', print_version: 2 }));
    renderUi(<IdCardRequestView id="r-1" office />, '/id-office/request/r-1');

    const make = (await screen.findByRole('button', { name: 'Make a new version' })) as HTMLButtonElement;
    expect(make.disabled).toBe(true);
    await screen.findByRole('option', { name: /v1, active/ });
    expect(screen.queryByRole('option', { name: /v2/ })).toBeNull();
    fireEvent.change(screen.getByLabelText(/Why is a new version needed/), { target: { value: 'Wrong colour' } });
    fireEvent.click(make);
    await screen.findByText('PDF version 2 is ready.');
    expect(generate).toHaveBeenCalledWith('r-1', { templateId: undefined, reason: 'Wrong colour' });
  });

  it('keeps the photo frame shape when a card is turned', () => {
    const el = { id: 'p', type: 'photo' as const, field: 'photo', label: 'Photo', x: 0.25, y: 0.2, w: 0.5, h: 0.35 };
    const turned = turnPhoto(el, 53.98, 85.6);
    expect((turned.w * 85.6) / (turned.h * 53.98)).toBeCloseTo((0.5 * 53.98) / (0.35 * 85.6), 2);
    expect(turned.x + turned.w / 2).toBeCloseTo(0.5, 3);
  });

  it('locks the PDF of a cancelled request', async () => {
    vi.spyOn(idCardRequests, 'get').mockResolvedValue(request({
      status: 'CANCELLED',
      print_versions: [{ version: 1, template_version: 1, page_count: 4, created_at: '2026-12-01T10:00:00Z', printed_at: null, available: true }],
    }));
    renderUi(<IdCardRequestView id="r-1" office />, '/id-office/request/r-1');
    expect(await screen.findByText(/its PDFs are locked/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: /Download PDF/ })).toBeNull();
    expect(screen.queryByRole('button', { name: /new version/ })).toBeNull();
  });
});
