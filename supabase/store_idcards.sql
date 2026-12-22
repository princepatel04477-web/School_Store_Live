-- School Store ID card requests on Supabase (phase 6): what teachers and the ID office do with ID cards.
--
-- Copies of schools/id_cards.py:
--   store_pay.idcard_list        = IdCardRequestViewSet.list        GET  /api/id-card-requests/
--   store_pay.idcard_get         = IdCardRequestViewSet.retrieve    GET  /api/id-card-requests/<id>/
--   store_pay.idcard_send        = IdCardRequestViewSet.create      POST /api/id-card-requests/
--   store_pay.idcard_set_status  = IdCardRequestViewSet.set_status  POST /api/id-card-requests/<id>/status/
--   store_pay.idcard_csv         = IdCardRequestViewSet.csv_file    GET  /api/id-card-requests/<id>/csv/
--   store_pay.office_schools     = IdOfficeSchoolsView.get          GET  /api/id-office/schools/[<id>/]
--   store_pay.office_classes     = IdOfficeClassesView.get          GET  /api/id-office/classes/
--   store_pay.office_class_add   = IdOfficeClassesView.post         POST /api/id-office/classes/
--   store_pay.office_class_remove= IdOfficeClassesView.delete       DELETE /api/id-office/classes/<id>/
-- The Sent / Not sent marker on the student list (id_card filter, id_card_status) is in store_parent.sql and
-- store_panel.sql. Django keeps: student photos (files on the store server), and making teacher logins and their
-- passwords (Django password hashes; issued_password is encrypted with Django's key).
--
-- PDFs, photo copies and emails are made by Django. A request saved here starts with print_status INTAKE (the
-- database default) and Django's schools.intake_id_card_requests task (schools/id_card_intake.py) takes it from
-- there within a minute. Templates, PDF files, print queue filters and staff cards are answered by Django.
--
-- Needs Django migration schools 0031 (it stops with an error, changing nothing, on an older database). Apply it
-- right after that migration: the version before it does not hide a teacher's own staff card from other teachers.
--
-- Each returns {"status", "body"}; status 0 = let Django answer. Writes never hand over after they have written.
-- Needs store_checkout.sql, store_orders.sql (_uuid_ok), store_panel.sql and store_admin.sql (paging helpers).
--
-- Apply:  psql -v ON_ERROR_STOP=1 -v app_role=store_app -U supabase_admin -d postgres -f store_idcards.sql

BEGIN;
SELECT set_config('store_pay.app_role', :'app_role', true);
SET LOCAL ROLE :"app_role";

-- ---- shared pieces ----

-- CanSeeIdCardRequests: NULL = go on; anyone else goes to Django (it also knows superusers).
CREATE OR REPLACE FUNCTION store_pay._idcard_gate(u store_pay.caller) RETURNS json LANGUAGE sql STABLE AS $$
  SELECT CASE WHEN u IS NULL OR u.role NOT IN ('BOSS', 'ADMIN', 'SCHOOL_ADMIN', 'TEACHER', 'ID_OFFICE')
              THEN store_pay._to_django() END
$$;

CREATE OR REPLACE FUNCTION store_pay._is_office(u store_pay.caller) RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
  -- (a row value IS NOT NULL only when every field is set, so test the role itself)
  SELECT coalesce(u.role IN ('BOSS', 'ID_OFFICE'), false)
$$;

-- Python str.strip(): every Unicode whitespace character at either end.
CREATE OR REPLACE FUNCTION store_pay._py_strip(t text) RETURNS text LANGUAGE sql IMMUTABLE AS $$
  SELECT regexp_replace(coalesce(t, ''), '^[\s\u0085   -     　\u001c-\u001f]+|[\s\u0085   -     　\u001c-\u001f]+$', '', 'g')
$$;

-- User.state_city_ids: an admin's city stands for its whole state.
CREATE OR REPLACE FUNCTION store_pay._in_admin_state(p_city uuid, p_admin_city uuid) RETURNS boolean
LANGUAGE sql STABLE AS $$
  SELECT coalesce(p_city = p_admin_city, false) OR EXISTS (
    SELECT 1 FROM public.schools_city mine JOIN public.schools_city c ON upper(c.state) = upper(mine.state)
    WHERE mine.id = p_admin_city AND store_pay._py_strip(mine.state) <> '' AND c.id = p_city)
$$;

-- IdCardRequestViewSet.get_queryset scope. A staff card is seen by the office and the teacher who sent it only.
CREATE OR REPLACE FUNCTION store_pay._idcard_visible(r public.schools_idcardrequest, u store_pay.caller) RETURNS boolean
LANGUAGE sql STABLE AS $$
  SELECT (store_pay._is_office(u) OR NOT r.teacher_card OR coalesce(r.sent_by_id = u.id, false)) AND CASE
    WHEN store_pay._is_office(u) THEN true
    WHEN u.role = 'ADMIN' THEN u.city_id IS NULL OR store_pay._in_admin_state(r.city_id, u.city_id)
    WHEN u.role = 'TEACHER' AND u.all_schools THEN true
    WHEN u.role = 'TEACHER' AND u.branch_id IS NOT NULL THEN r.branch_id IS NOT DISTINCT FROM u.branch_id
    WHEN u.role IN ('TEACHER', 'SCHOOL_ADMIN') AND u.school_id IS NOT NULL THEN r.school_id = u.school_id
    ELSE false END
$$;

-- common/scoping.apply_user_scope(Student, branch_field="branch_id") for the roles that send.
CREATE OR REPLACE FUNCTION store_pay._student_in_scope(s public.schools_student, u store_pay.caller) RETURNS boolean
LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE
    WHEN u.role = 'BOSS' THEN true
    WHEN u.role = 'ADMIN' THEN u.city_id IS NULL OR s.city_id = u.city_id
    WHEN u.role = 'TEACHER' AND u.all_schools THEN true
    WHEN u.role = 'TEACHER' AND u.branch_id IS NOT NULL THEN s.branch_id IS NOT DISTINCT FROM u.branch_id
    WHEN u.role IN ('TEACHER', 'SCHOOL_ADMIN') THEN u.school_id IS NOT NULL AND s.school_id = u.school_id
    ELSE false END
$$;

-- SchoolBranch.display_name
CREATE OR REPLACE FUNCTION store_pay._branch_name(p_branch uuid) RETURNS text LANGUAGE sql STABLE AS $$
  SELECT coalesce(nullif(b.name, ''), sc.name)
  FROM public.schools_schoolbranch b JOIN public.schools_school sc ON sc.id = b.school_id WHERE b.id = p_branch
$$;

-- `__icontains` as Django writes it on Postgres: UPPER(col) LIKE UPPER('%term%') with \ % _ escaped.
CREATE OR REPLACE FUNCTION store_pay._icontains(col text, term text) RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
  SELECT upper(col) LIKE '%' || upper(replace(replace(replace(term, '\', '\\'), '%', '\%'), '_', '\_')) || '%'
$$;


-- schools.views._class_key: "Class 5" / "std 5" / "5" -> "5"
CREATE OR REPLACE FUNCTION store_pay._class_key(p text) RETURNS text LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
  bare text := store_pay._py_strip(p);
  pre text;
BEGIN
  FOREACH pre IN ARRAY ARRAY['Class ', 'class ', 'Std ', 'std '] LOOP
    IF left(bare, length(pre)) = pre THEN bare := substr(bare, length(pre) + 1); END IF;
  END LOOP;
  RETURN lower(store_pay._py_strip(bare));
END $$;

-- ---- requests ----

-- Python datetime.isoformat() of a UTC time, as the detail lists send it: "+00:00", not "Z".
CREATE OR REPLACE FUNCTION store_pay._iso_py(ts timestamptz) RETURNS text LANGUAGE sql STABLE AS $$
  SELECT regexp_replace(store_pay._iso_utc(ts), 'Z$', '+00:00')
$$;

CREATE OR REPLACE FUNCTION store_pay._idcard_status_label(p text) RETURNS text LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE p WHEN 'NEW' THEN 'New' WHEN 'PRINTING' THEN 'Printing' WHEN 'DELIVERED' THEN 'Delivered'
                WHEN 'CANCELLED' THEN 'Cancelled' ELSE p END
$$;

-- IdCardRequestSerializer
CREATE OR REPLACE FUNCTION store_pay._idcard_row(r public.schools_idcardrequest) RETURNS jsonb LANGUAGE sql STABLE AS $$
  SELECT jsonb_build_object(
    'id', r.id, 'request_number', r.request_number, 'school', r.school_id, 'school_name', sc.name,
    'school_code', sc.code, 'branch', r.branch_id,
    'branch_name', CASE WHEN r.branch_id IS NULL THEN NULL ELSE store_pay._branch_name(r.branch_id) END,
    'city_name', ci.name, 'sent_by_name', r.sent_by_name, 'note', r.note, 'status', r.status,
    'status_label', store_pay._idcard_status_label(r.status),
    'template', r.template_id, 'template_name', t.name, 'template_version', t.version,
    'status_changed_by_name', CASE WHEN cb.id IS NULL THEN ''
      ELSE coalesce(nullif(btrim(cb.first_name || ' ' || cb.last_name), ''), cb.username) END,
    'status_changed_at', store_pay._iso_local(r.status_changed_at),
    'print_status', r.print_status,
    'print_status_label', CASE r.print_status
      WHEN 'LEGACY' THEN 'Legacy (no template pinned)' WHEN 'INTAKE' THEN 'Received, getting ready'
      WHEN 'PENDING' THEN 'Pending generation' WHEN 'GENERATING' THEN 'Generating PDF'
      WHEN 'READY' THEN 'Ready to print' WHEN 'NEEDS_TEMPLATE' THEN 'Missing template'
      WHEN 'FAILED' THEN 'Generation failed' WHEN 'PURGED' THEN 'Print file removed (photo privacy)'
      ELSE r.print_status END,
    'print_error', r.print_error, 'print_page_count', r.print_page_count,
    'print_generated_at', store_pay._iso_local(r.print_generated_at), 'print_version', r.print_version,
    'print_metadata', r.print_metadata - 'cards', 'has_print_pdf', r.print_artifact <> '',
    'teacher_card', r.teacher_card,
    'office_note', r.office_note, 'student_count', r.student_count,
    'created_at', store_pay._iso_local(r.created_at), 'updated_at', store_pay._iso_local(r.updated_at))
  FROM public.schools_school sc
  LEFT JOIN public.schools_city ci ON ci.id = r.city_id
  LEFT JOIN public.schools_idcardtemplate t ON t.id = r.template_id
  LEFT JOIN public.accounts_user cb ON cb.id = r.status_changed_by_id
  WHERE sc.id = r.school_id
$$;

-- IdCardRequestDetailSerializer: the row plus each child with the copy that was sent.
CREATE OR REPLACE FUNCTION store_pay._idcard_detail(r public.schools_idcardrequest, u store_pay.caller) RETURNS jsonb
LANGUAGE sql STABLE AS $$
  SELECT store_pay._idcard_row(r) || jsonb_build_object('students', coalesce((
    SELECT jsonb_agg(jsonb_build_object(
             'id', x.id::text, 'student', x.student_id::text, 'details', x.details,
             'photo_url', CASE WHEN r.teacher_card THEN '/api/id-card-requests/' || r.id || '/portrait/'
                               WHEN x.portrait_snapshot <> '' THEN
                                 '/api/id-card-requests/' || r.id || '/rows/' || x.id || '/photo/?v='
                                 || floor(extract(epoch FROM r.created_at))::bigint
                               WHEN s.id IS NULL OR coalesce(s.photo, '') = '' OR x.photo_pinned THEN NULL
                               ELSE CASE WHEN store_pay._is_office(u) THEN '/api/id-office/students/' ELSE '/api/students/' END
                                    || s.id || '/photo/?v='
                                    || coalesce(floor(extract(epoch FROM s.updated_at))::bigint, 0) END,
             'changed_since', s.id IS NOT NULL AND s.id_card_sent_at IS NULL)
           ORDER BY x.details -> 'class_name', x.details -> 'section', x.details -> 'name', x.id)
    FROM public.schools_idcardrequeststudent x
    LEFT JOIN public.schools_student s ON s.id = x.student_id
    WHERE x.request_id = r.id), '[]'::jsonb),
    'status_events', coalesce((
      SELECT jsonb_agg(jsonb_build_object(
               'id', e.id::text, 'from_status', e.from_status, 'to_status', e.to_status, 'note', e.note,
               'changed_by_name', e.changed_by_name, 'created_at', store_pay._iso_py(e.created_at))
             ORDER BY e.created_at DESC)
      FROM (SELECT * FROM public.schools_idcardrequeststatusevent WHERE request_id = r.id
            ORDER BY created_at DESC LIMIT 30) e), '[]'::jsonb),
    'notifications', CASE WHEN store_pay._is_office(u) OR u.role = 'SCHOOL_ADMIN' THEN coalesce((
      SELECT jsonb_agg(jsonb_build_object(
               'id', n.id::text, 'recipient_email', n.recipient_email, 'recipient_role', n.recipient_role,
               'status', n.status,
               'status_label', CASE n.status WHEN 'QUEUED' THEN 'Queued' WHEN 'SENDING' THEN 'Sending'
                 WHEN 'SENT' THEN 'Sent' WHEN 'FAILED' THEN 'Failed'
                 WHEN 'AMBIGUOUS' THEN 'Delivery uncertain (check SMTP)' WHEN 'SKIPPED' THEN 'Skipped'
                 ELSE n.status END,
               'attempts', n.attempts, 'max_attempts', n.max_attempts, 'last_error', n.last_error,
               'sent_at', store_pay._iso_py(n.sent_at), 'created_at', store_pay._iso_py(n.created_at))
             ORDER BY n.created_at DESC)
      FROM (SELECT * FROM public.schools_idcardnotificationevent WHERE request_id = r.id
            ORDER BY created_at DESC LIMIT 20) n), '[]'::jsonb) ELSE '[]'::jsonb END,
    'print_versions', CASE WHEN store_pay._is_office(u) THEN coalesce((
      SELECT jsonb_agg(jsonb_build_object(
               'version', a.version, 'template_version', a.metadata -> 'template_version', 'page_count', a.page_count,
               'created_at', store_pay._iso_py(a.created_at), 'printed_at', store_pay._iso_py(a.printed_at),
               'available', a.file <> '')
             ORDER BY a.version DESC)
      FROM (SELECT * FROM public.schools_idcardprintartifact WHERE request_id = r.id
            ORDER BY version DESC LIMIT 30) a), '[]'::jsonb) ELSE '[]'::jsonb END)
$$;

-- GET /api/id-card-requests/   filters: school, branch, status, search; BoundedPageNumberPagination (25, max 50)
CREATE OR REPLACE FUNCTION store_pay.idcard_list(p_filters jsonb DEFAULT '{}', p_base text DEFAULT '', p_page text DEFAULT '',
                                                p_page_size text DEFAULT '') RETURNS json LANGUAGE plpgsql STABLE AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._idcard_gate(u);
  f jsonb := coalesce(p_filters, '{}');
  size int := store_pay._page_size(p_page_size, 25, 50);
  total bigint;
  pg record;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  SELECT count(*) INTO total FROM public.schools_idcardrequest r WHERE store_pay._idcard_list_ok(r, u, f);
  SELECT * INTO pg FROM store_pay._page_links(p_base, p_page, size, total);
  IF pg.pg IS NULL THEN RETURN store_pay._ret(404, '{"detail": "Invalid page."}'); END IF;
  RETURN store_pay._ret(200, pg.body || jsonb_build_object('results', coalesce((
    SELECT jsonb_agg(store_pay._idcard_row(x) ORDER BY x.created_at DESC, x.id DESC)
    FROM (SELECT * FROM public.schools_idcardrequest r WHERE store_pay._idcard_list_ok(r, u, f)
          ORDER BY r.created_at DESC, r.id DESC OFFSET (pg.pg - 1) * size LIMIT size) x), '[]'::jsonb)));
END $$;

CREATE OR REPLACE FUNCTION store_pay._idcard_list_ok(r public.schools_idcardrequest, u store_pay.caller, f jsonb)
RETURNS boolean LANGUAGE sql STABLE AS $$
  SELECT store_pay._idcard_visible(r, u)
     AND (coalesce(f ->> 'school', '') = '' OR r.school_id = (f ->> 'school')::uuid)
     AND (coalesce(f ->> 'branch', '') = '' OR r.branch_id = (f ->> 'branch')::uuid)
     AND (coalesce(f ->> 'status', '') = '' OR r.status = upper(f ->> 'status'))
     AND (store_pay._py_strip(f ->> 'search') = ''
          OR store_pay._icontains(r.request_number, store_pay._py_strip(f ->> 'search'))
          OR EXISTS (SELECT 1 FROM public.schools_school sc
                     WHERE sc.id = r.school_id AND store_pay._icontains(sc.name, store_pay._py_strip(f ->> 'search'))))
$$;

-- GET /api/id-card-requests/<id>/   (an id the caller cannot see: Django's 404)
CREATE OR REPLACE FUNCTION store_pay.idcard_get(p_id text) RETURNS json LANGUAGE plpgsql STABLE AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._idcard_gate(u);
  r public.schools_idcardrequest;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  SELECT * INTO r FROM public.schools_idcardrequest WHERE id = p_id::uuid;
  IF r.id IS NULL OR NOT store_pay._idcard_visible(r, u) THEN RETURN store_pay._to_django(); END IF;
  RETURN store_pay._ret(200, store_pay._idcard_detail(r, u));
END $$;

-- _card_details(student): what the card shows, copied when sent.
CREATE OR REPLACE FUNCTION store_pay._card_details(s public.schools_student) RETURNS jsonb LANGUAGE sql STABLE AS $$
  SELECT jsonb_build_object(
    'card_number', coalesce(nullif(s.card_number, ''), s.id::text),
    'father_name', s.father_name, 'mother_name', s.mother_name,
    'father_mobile', s.father_mobile, 'mother_mobile', s.mother_mobile, 'remark', s.remark,
    'name', s.name, 'gr_number', s.gr_number,
    'class_name', CASE WHEN s.grade_id IS NOT NULL THEN (SELECT g.name FROM public.schools_grade g WHERE g.id = s.grade_id)
                       ELSE s.class END,
    'section', s.section, 'gender', s.gender,
    'date_of_birth', CASE WHEN s.date_of_birth IS NULL THEN '' ELSE s.date_of_birth::text END,
    'blood_group', s.blood_group, 'father_or_guardian_name', s.father_or_guardian_name,
    'phone', s.roster_phone, 'address', s.address, 'has_photo', coalesce(s.photo, '') <> '')
$$;

-- _new_request_number(): ID-<yymmdd in India>-<4 hex>
CREATE OR REPLACE FUNCTION store_pay._idcard_number() RETURNS text LANGUAGE plpgsql VOLATILE AS $$
DECLARE
  stamp text := to_char(now() AT TIME ZONE 'Asia/Kolkata', 'YYMMDD');
  n text;
BEGIN
  FOR i IN 1..20 LOOP
    n := 'ID-' || stamp || '-' || upper(encode(extensions.gen_random_bytes(2), 'hex'));
    IF NOT EXISTS (SELECT 1 FROM public.schools_idcardrequest WHERE request_number = n) THEN RETURN n; END IF;
  END LOOP;
  RETURN 'ID-' || stamp || '-' || upper(encode(extensions.gen_random_bytes(4), 'hex'));
END $$;

-- DRF CharField(allow_blank=True, max_length=1000) as the phone sends it: a string, at most 1000 after strip.
-- NULL = not a plain value (Django answers).
CREATE OR REPLACE FUNCTION store_pay._note_value(v jsonb) RETURNS text LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE WHEN jsonb_typeof(v) = 'string' AND length(store_pay._py_strip(v #>> '{}')) <= 1000
              THEN store_pay._py_strip(v #>> '{}') END
$$;

-- POST /api/id-card-requests/   {"student_ids": [uuid, ...], "note": "..."}
CREATE OR REPLACE FUNCTION store_pay.idcard_send(p_data jsonb) RETURNS json LANGUAGE plpgsql AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  d jsonb := p_data;
  ids uuid[];
  v_note text := '';
  kids public.schools_student[];
  first_kid public.schools_student;
  already text[];
  branch_ids uuid[];
  r public.schools_idcardrequest;
  sender text;
BEGIN
  IF u IS NULL OR u.role NOT IN ('BOSS', 'SCHOOL_ADMIN', 'TEACHER') THEN RETURN store_pay._to_django(); END IF;
  -- SendIdCardRequestSerializer: only the plain shapes; DRF's own messages come from Django.
  IF jsonb_typeof(d) IS DISTINCT FROM 'object' OR jsonb_typeof(d -> 'student_ids') IS DISTINCT FROM 'array' THEN
    RETURN store_pay._to_django();
  END IF;
  IF jsonb_array_length(d -> 'student_ids') NOT BETWEEN 1 AND 500
     OR EXISTS (SELECT 1 FROM jsonb_array_elements(d -> 'student_ids') e WHERE NOT store_pay._uuid_ok(e)) THEN
    RETURN store_pay._to_django();
  END IF;
  IF d ? 'note' THEN
    v_note := store_pay._note_value(d -> 'note');
    IF v_note IS NULL THEN RETURN store_pay._to_django(); END IF;
  END IF;
  -- dict.fromkeys: first appearance wins
  SELECT array_agg(x.v ORDER BY x.n) INTO ids FROM (
    SELECT (e #>> '{}')::uuid AS v, min(n) AS n
    FROM jsonb_array_elements(d -> 'student_ids') WITH ORDINALITY AS t(e, n) GROUP BY 1) x;

  -- The students, locked, in Student.Meta.ordering (school, class, section, name).
  SELECT array_agg(s ORDER BY s.school_id, s.class, s.section, s.name, s.id) INTO kids FROM (
    SELECT * FROM public.schools_student s
    WHERE s.id = ANY (ids) AND s.active AND store_pay._student_in_scope(s, u) ORDER BY s.id FOR UPDATE) s;
  IF coalesce(cardinality(kids), 0) <> cardinality(ids) THEN
    RETURN store_pay._ret(400, '{"student_ids": "Some of these students could not be found. Refresh and try again."}');
  END IF;
  IF (SELECT count(DISTINCT k.school_id) FROM unnest(kids) k) <> 1 THEN
    RETURN store_pay._ret(400, '{"student_ids": "Send one school at a time."}');
  END IF;
  SELECT array_agg(t.name ORDER BY t.ordinality) INTO already FROM unnest(kids) WITH ORDINALITY AS t
  WHERE t.id_card_sent_at IS NOT NULL;
  IF already IS NOT NULL THEN
    RETURN store_pay._ret(400, jsonb_build_object('student_ids', 'Already sent: '
      || array_to_string(already[1:5], ', ')
      || CASE WHEN cardinality(already) > 5 THEN ' and ' || (cardinality(already) - 5) || ' more' ELSE '' END || '.'));
  END IF;

  first_kid := kids[1];
  SELECT array_agg(DISTINCT k.branch_id) INTO branch_ids FROM unnest(kids) k;
  -- _display_name(user)
  SELECT coalesce(nullif(btrim(x.first_name || ' ' || x.last_name), ''), x.username) INTO sender
  FROM public.accounts_user x WHERE x.id = u.id;
  INSERT INTO public.schools_idcardrequest (id, request_number, school_id, branch_id, city_id, sent_by_id, sent_by_name,
                                           note, status, office_note, student_count, created_at, updated_at,
                                           status_changed_by_id, status_changed_at)
  VALUES (gen_random_uuid(), store_pay._idcard_number(), first_kid.school_id,
          CASE WHEN cardinality(branch_ids) = 1 THEN branch_ids[1] END, first_kid.city_id,
          CASE WHEN sender IS NULL THEN NULL ELSE u.id END, coalesce(sender, u.username), v_note, 'NEW', '',
          cardinality(kids), now(), now(), CASE WHEN sender IS NULL THEN NULL ELSE u.id END, now())
  RETURNING * INTO r;  -- print_status is INTAKE by default: Django now makes the photo copies, PDF and emails
  INSERT INTO public.schools_idcardrequeststatusevent (id, request_id, from_status, to_status, note, changed_by_id,
                                                      changed_by_name, created_at)
  VALUES (gen_random_uuid(), r.id, '', 'NEW', coalesce(nullif(v_note, ''), 'Student ID card request submitted.'),
          r.sent_by_id, r.sent_by_name, r.created_at);
  INSERT INTO public.schools_idcardrequeststudent (id, request_id, student_id, details)
  SELECT gen_random_uuid(), r.id, k.id, store_pay._card_details(k) FROM unnest(kids) k;
  UPDATE public.schools_student SET id_card_sent_at = now() WHERE id = ANY (ids);
  RETURN store_pay._ret(201, store_pay._idcard_detail(r, u));
END $$;

-- POST /api/id-card-requests/<id>/status/   {"status": NEW|PRINTING|DELIVERED|CANCELLED, "office_note"?}
CREATE OR REPLACE FUNCTION store_pay.idcard_set_status(p_id text, p_data jsonb) RETURNS json LANGUAGE plpgsql AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._idcard_gate(u);
  d jsonb := p_data;
  r public.schools_idcardrequest;
  new_status text;
  old_status text;
  v_office text;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  IF NOT store_pay._is_office(u) THEN
    RETURN store_pay._ret(403, '{"detail": "Only the ID office changes a request''s status."}');
  END IF;
  SELECT * INTO r FROM public.schools_idcardrequest WHERE id = p_id::uuid FOR UPDATE;
  IF r.id IS NULL THEN RETURN store_pay._to_django(); END IF;
  IF jsonb_typeof(d) IS DISTINCT FROM 'object' OR jsonb_typeof(d -> 'status') IS DISTINCT FROM 'string'
     OR d ->> 'status' NOT IN ('NEW', 'PRINTING', 'DELIVERED', 'CANCELLED') THEN
    RETURN store_pay._to_django();
  END IF;
  new_status := d ->> 'status';
  IF d ? 'office_note' THEN
    v_office := store_pay._note_value(d -> 'office_note');
    IF v_office IS NULL THEN RETURN store_pay._to_django(); END IF;
  END IF;
  old_status := r.status;
  -- NEXT_STATUS: cancelled is final.
  IF new_status <> old_status AND NOT (CASE old_status
       WHEN 'NEW' THEN new_status IN ('PRINTING', 'CANCELLED')
       WHEN 'PRINTING' THEN new_status IN ('DELIVERED', 'NEW', 'CANCELLED')
       WHEN 'DELIVERED' THEN new_status = 'PRINTING' ELSE false END) THEN
    RETURN store_pay._ret(400, jsonb_build_object('status', format('A request that is %s cannot move to %s.',
      store_pay._idcard_status_label(old_status), store_pay._idcard_status_label(new_status))));
  END IF;
  -- Requests from before templates existed (LEGACY) are printed from the list, without a PDF.
  IF new_status = 'PRINTING' AND old_status <> 'PRINTING' AND r.print_status NOT IN ('LEGACY', 'READY') THEN
    RETURN store_pay._ret(400, '{"status": "Generate the print-ready PDF before moving this request to Printing."}');
  END IF;
  UPDATE public.schools_idcardrequest q
  SET status = new_status, office_note = coalesce(v_office, q.office_note), updated_at = now(),
      status_changed_by_id = CASE WHEN new_status <> old_status THEN u.id ELSE q.status_changed_by_id END,
      status_changed_at = CASE WHEN new_status <> old_status THEN now() ELSE q.status_changed_at END,
      -- A PDF still being made is dropped when it finishes.
      print_token = CASE WHEN new_status = 'CANCELLED' THEN '' ELSE q.print_token END,
      print_error = CASE WHEN new_status = 'CANCELLED' AND q.print_status IN ('INTAKE', 'PENDING', 'GENERATING')
                         THEN 'Cancelled before the PDF was made.' ELSE q.print_error END,
      print_status = CASE WHEN new_status = 'CANCELLED' AND q.print_status IN ('INTAKE', 'PENDING', 'GENERATING')
                          THEN 'FAILED' ELSE q.print_status END
  WHERE q.id = r.id RETURNING * INTO r;
  IF new_status = 'PRINTING' AND old_status <> 'PRINTING' THEN
    UPDATE public.schools_idcardprintartifact a SET printed_at = now()
    WHERE a.request_id = r.id AND a.version = r.print_version AND a.printed_at IS NULL;
  END IF;
  INSERT INTO public.schools_idcardrequeststatusevent (id, request_id, from_status, to_status, note, changed_by_id,
                                                      changed_by_name, created_at)
  SELECT gen_random_uuid(), r.id, old_status, new_status, coalesce(v_office, ''), x.id,
         coalesce(nullif(btrim(x.first_name || ' ' || x.last_name), ''), x.username), clock_timestamp()
  FROM public.accounts_user x WHERE x.id = u.id;
  IF new_status = 'CANCELLED' THEN
    -- The cards were not made: these students show "Not sent" again, unless a newer request carries them.
    UPDATE public.schools_student s SET id_card_sent_at = NULL
    WHERE s.id IN (SELECT x.student_id FROM public.schools_idcardrequeststudent x
                   WHERE x.request_id = r.id AND x.student_id IS NOT NULL)
      AND NOT EXISTS (SELECT 1 FROM public.schools_idcardrequeststudent y
                      JOIN public.schools_idcardrequest q ON q.id = y.request_id
                      WHERE y.student_id = s.id AND q.created_at > r.created_at AND q.status <> 'CANCELLED');
  END IF;
  RETURN store_pay._ret(200, store_pay._idcard_detail(r, u));
END $$;

-- csv.writer (excel dialect, QUOTE_MINIMAL): one field
CREATE OR REPLACE FUNCTION store_pay._csv_field(v text) RETURNS text LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE WHEN v IS NULL THEN ''
              WHEN v ~ '[,"\r\n]' THEN '"' || replace(v, '"', '""') || '"'
              ELSE v END
$$;
CREATE OR REPLACE FUNCTION store_pay._csv_row(VARIADIC f text[]) RETURNS text LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE WHEN cardinality(f) = 1 AND coalesce(f[1], '') = '' THEN '""'
              ELSE (SELECT string_agg(store_pay._csv_field(x), ',' ORDER BY n) FROM unnest(f) WITH ORDINALITY t(x, n)) END
         || E'\r\n'
$$;
-- str() of a JSON value the way csv.writer writes what details.get() returns
CREATE OR REPLACE FUNCTION store_pay._csv_value(v jsonb) RETURNS text LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE jsonb_typeof(v) WHEN 'string' THEN v #>> '{}' WHEN 'null' THEN '' WHEN 'boolean' THEN
              CASE WHEN v = 'true' THEN 'True' ELSE 'False' END
              WHEN 'number' THEN v #>> '{}' ELSE coalesce(v::text, '') END
$$;

-- A value a spreadsheet would run as a formula gets a leading '.
CREATE OR REPLACE FUNCTION store_pay._csv_safe(v jsonb) RETURNS text LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE WHEN store_pay._py_strip(store_pay._csv_value(v)) ~ '^[=+@-]' THEN '''' ELSE '' END || store_pay._csv_value(v)
$$;

-- GET /api/id-card-requests/<id>/csv/   -> {"filename", "text"}; the Worker sends it as a text/csv download.
CREATE OR REPLACE FUNCTION store_pay.idcard_csv(p_id text) RETURNS json LANGUAGE plpgsql STABLE AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  gate json := store_pay._idcard_gate(u);
  r public.schools_idcardrequest;
  school_name text;
  out text;
BEGIN
  IF gate IS NOT NULL THEN RETURN gate; END IF;
  SELECT * INTO r FROM public.schools_idcardrequest WHERE id = p_id::uuid;
  IF r.id IS NULL OR NOT store_pay._idcard_visible(r, u) THEN RETURN store_pay._to_django(); END IF;
  SELECT name INTO school_name FROM public.schools_school WHERE id = r.school_id;
  out := E'﻿'
    || store_pay._csv_row('School', school_name, 'Request', r.request_number, 'Sent',
                          to_char(r.created_at AT TIME ZONE 'Asia/Kolkata', 'DD Mon YYYY'))
    || E'\r\n'
    || store_pay._csv_row('Name', 'GR number', 'Class', 'Section', 'Gender', 'Date of birth', 'Blood group',
                          'Guardian', 'Phone', 'Address', 'Photo', 'Card type', 'Unique ID', 'Father', 'Father mobile',
                          'Mother', 'Mother mobile', 'Remark', 'Designation', 'Employee ID', 'Joining date',
                          'Qualification', 'Husband name')
    || coalesce((SELECT string_agg(store_pay._csv_row(
         store_pay._csv_safe(x.details -> 'name'), store_pay._csv_safe(x.details -> 'gr_number'),
         store_pay._csv_safe(x.details -> 'class_name'), store_pay._csv_safe(x.details -> 'section'),
         store_pay._csv_safe(x.details -> 'gender'), store_pay._csv_safe(x.details -> 'date_of_birth'),
         store_pay._csv_safe(x.details -> 'blood_group'), store_pay._csv_safe(x.details -> 'father_or_guardian_name'),
         store_pay._csv_safe(x.details -> 'phone'), store_pay._csv_safe(x.details -> 'address'),
         CASE WHEN x.details -> 'has_photo' IS NOT NULL AND x.details -> 'has_photo' NOT IN
                   ('false', 'null', '0', '""', '[]', '{}') THEN 'Yes' ELSE 'No' END,
         CASE WHEN r.teacher_card THEN 'Teacher' ELSE 'Student' END,
         store_pay._csv_safe(x.details -> 'card_number'), store_pay._csv_safe(x.details -> 'father_name'),
         store_pay._csv_safe(x.details -> 'father_mobile'), store_pay._csv_safe(x.details -> 'mother_name'),
         store_pay._csv_safe(x.details -> 'mother_mobile'), store_pay._csv_safe(x.details -> 'remark'),
         store_pay._csv_safe(x.details -> 'designation'), store_pay._csv_safe(x.details -> 'employee_id'),
         store_pay._csv_safe(x.details -> 'joining_date'), store_pay._csv_safe(x.details -> 'qualification'),
         store_pay._csv_safe(x.details -> 'husband_name')),
         '' ORDER BY x.details -> 'class_name', x.details -> 'section', x.details -> 'name', x.id)
       FROM public.schools_idcardrequeststudent x WHERE x.request_id = r.id), '');
  RETURN store_pay._ret(200, jsonb_build_object('filename', r.request_number || '.csv', 'text', out));
END $$;

-- ---- the ID office panel ----

CREATE OR REPLACE FUNCTION store_pay._has_card_design(p_school uuid, p_type text) RETURNS boolean LANGUAGE sql STABLE AS $$
  SELECT EXISTS (SELECT 1 FROM public.schools_idcardtemplate t
                 WHERE t.school_id = p_school AND t.card_type = p_type AND t.is_active)
$$;

-- GET /api/id-office/schools/  (search, has_new; 25 a page)  and  /api/id-office/schools/<id>/
CREATE OR REPLACE FUNCTION store_pay.office_schools(p_id text DEFAULT '', p_filters jsonb DEFAULT '{}', p_base text DEFAULT '',
                                                   p_page text DEFAULT '', p_page_size text DEFAULT '')
RETURNS json LANGUAGE plpgsql STABLE AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  f jsonb := coalesce(p_filters, '{}');
  size int := store_pay._page_size(p_page_size, 25, 50);
  sc public.schools_school;
  total bigint;
  pg record;
BEGIN
  IF NOT store_pay._is_office(u) THEN RETURN store_pay._to_django(); END IF;
  IF coalesce(p_id, '') <> '' THEN
    SELECT * INTO sc FROM public.schools_school WHERE id = p_id::uuid;
    IF sc.id IS NULL THEN RETURN store_pay._to_django(); END IF;
    RETURN store_pay._ret(200, jsonb_build_object(
      'id', sc.id::text, 'name', sc.name, 'code', sc.code,
      'city_name', (SELECT name FROM public.schools_city WHERE id = sc.city_id), 'active', sc.active,
      'contact_email', sc.contact_email, 'id_card_notification_emails', sc.id_card_notification_emails,
      'student_template_active', store_pay._has_card_design(sc.id, 'STUDENT'),
      'teacher_template_active', store_pay._has_card_design(sc.id, 'TEACHER'),
      'branches', coalesce((SELECT jsonb_agg(jsonb_build_object('id', b.id::text, 'name', coalesce(nullif(b.name, ''), sc.name))
                                             ORDER BY b.name, b.id)
                            FROM public.schools_schoolbranch b WHERE b.school_id = sc.id), '[]'::jsonb)));
  END IF;
  SELECT count(*) INTO total FROM public.schools_school s WHERE store_pay._office_school_ok(s, f);
  SELECT * INTO pg FROM store_pay._page_links(p_base, p_page, size, total);
  IF pg.pg IS NULL THEN RETURN store_pay._ret(404, '{"detail": "Invalid page."}'); END IF;
  RETURN store_pay._ret(200, pg.body || jsonb_build_object('results', coalesce((
    SELECT jsonb_agg(jsonb_build_object(
             'id', x.id::text, 'name', x.name, 'code', x.code,
             'city_name', (SELECT name FROM public.schools_city WHERE id = x.city_id),
             'class_count', (SELECT count(*) FROM public.schools_schoolclass c WHERE c.school_id = x.id AND c.active),
             'teacher_count', (SELECT count(*) FROM public.accounts_user t
                               WHERE t.school_id = x.id AND t.role = 'TEACHER' AND t.is_active),
             'new_request_count', (SELECT count(*) FROM public.schools_idcardrequest q
                                   WHERE q.school_id = x.id AND q.status = 'NEW'),
             'student_template_active', store_pay._has_card_design(x.id, 'STUDENT'),
             'teacher_template_active', store_pay._has_card_design(x.id, 'TEACHER'))
           ORDER BY x.name, x.id)
    FROM (SELECT * FROM public.schools_school s WHERE store_pay._office_school_ok(s, f)
          ORDER BY s.name, s.id OFFSET (pg.pg - 1) * size LIMIT size) x), '[]'::jsonb)));
END $$;

CREATE OR REPLACE FUNCTION store_pay._office_school_ok(s public.schools_school, f jsonb) RETURNS boolean LANGUAGE sql STABLE AS $$
  SELECT s.active
     AND (store_pay._py_strip(f ->> 'search') = ''
          OR store_pay._icontains(s.name, store_pay._py_strip(f ->> 'search'))
          OR store_pay._icontains(s.code, store_pay._py_strip(f ->> 'search'))
          OR EXISTS (SELECT 1 FROM public.schools_city ci
                     WHERE ci.id = s.city_id AND store_pay._icontains(ci.name, store_pay._py_strip(f ->> 'search'))))
     AND (coalesce(f ->> 'has_new', '') NOT IN ('1', 'true')
          OR EXISTS (SELECT 1 FROM public.schools_idcardrequest q WHERE q.school_id = s.id AND q.status = 'NEW'))
$$;

-- SchoolClassSerializer
CREATE OR REPLACE FUNCTION store_pay._school_class_row(c public.schools_schoolclass) RETURNS jsonb LANGUAGE sql STABLE AS $$
  SELECT jsonb_build_object(
    'id', c.id, 'school', c.school_id, 'school_name', (SELECT name FROM public.schools_school WHERE id = c.school_id),
    'branch', c.branch_id, 'branch_name', CASE WHEN c.branch_id IS NULL THEN NULL ELSE store_pay._branch_name(c.branch_id) END,
    'class_name', c.class_name, 'section', c.section, 'label', store_pay._py_strip(c.class_name || c.section),
    'active', c.active, 'created_at', store_pay._iso_local(c.created_at))
$$;

-- _add_class_counts(rows, None): every active student of the school in that class tile.
CREATE OR REPLACE FUNCTION store_pay._class_counts(c public.schools_schoolclass) RETURNS jsonb LANGUAGE sql STABLE AS $$
  SELECT jsonb_build_object('student_count', count(*),
                            'photo_count', count(*) FILTER (WHERE coalesce(s.photo, '') <> ''),
                            'not_sent_count', count(*) FILTER (WHERE s.id_card_sent_at IS NULL))
  FROM public.schools_student s
  WHERE s.school_id = c.school_id AND s.active
    AND (c.branch_id IS NULL OR s.branch_id = c.branch_id)
    AND store_pay._class_key(s.class) = store_pay._class_key(c.class_name)
    AND upper(coalesce(s.section, '')) = upper(coalesce(c.section, ''))
$$;

-- GET /api/id-office/classes/?school=<id>[&branch=<id>]
CREATE OR REPLACE FUNCTION store_pay.office_classes(p_filters jsonb DEFAULT '{}') RETURNS json LANGUAGE plpgsql STABLE AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  f jsonb := coalesce(p_filters, '{}');
BEGIN
  IF NOT store_pay._is_office(u) THEN RETURN store_pay._to_django(); END IF;
  IF coalesce(f ->> 'school', '') = '' THEN RETURN store_pay._ret(400, '{"school": "Choose a school."}'); END IF;
  RETURN store_pay._ret(200, jsonb_build_object('results', coalesce((
    SELECT jsonb_agg(store_pay._school_class_row(x) || store_pay._class_counts(x) ORDER BY x.class_name, x.section, x.id)
    FROM (SELECT * FROM public.schools_schoolclass c
          WHERE c.school_id = (f ->> 'school')::uuid AND c.active
            AND (coalesce(f ->> 'branch', '') = '' OR c.branch_id = (f ->> 'branch')::uuid)
          ORDER BY c.class_name, c.section, c.id LIMIT 300) x), '[]'::jsonb)));
END $$;

-- POST /api/id-office/classes/   {"school", "branch"?, "class_name", "sections": [..] | "A, B"}
CREATE OR REPLACE FUNCTION store_pay.office_class_add(p_data jsonb) RETURNS json LANGUAGE plpgsql AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  d jsonb := p_data;
  school uuid;
  branch uuid;
  v_class text;
  raw jsonb;
  parts text[];
  sections text[] := '{}';
  sec text;
  existing public.schools_schoolclass;
  made public.schools_schoolclass;
  added jsonb := '[]';
  skipped jsonb := '[]';
BEGIN
  IF NOT store_pay._is_office(u) THEN RETURN store_pay._to_django(); END IF;
  IF jsonb_typeof(d) IS DISTINCT FROM 'object' OR NOT store_pay._uuid_ok(d -> 'school') THEN RETURN store_pay._to_django(); END IF;
  school := (d ->> 'school')::uuid;
  IF NOT EXISTS (SELECT 1 FROM public.schools_school WHERE id = school) THEN RETURN store_pay._to_django(); END IF;
  -- request.data.get("branch"): falsy = no branch
  IF d ? 'branch' AND d -> 'branch' NOT IN ('null', '""', 'false', '0', '[]', '{}') THEN
    IF NOT store_pay._uuid_ok(d -> 'branch') THEN RETURN store_pay._to_django(); END IF;
    branch := (d ->> 'branch')::uuid;
    IF NOT EXISTS (SELECT 1 FROM public.schools_schoolbranch WHERE id = branch AND school_id = school) THEN
      RETURN store_pay._to_django();
    END IF;
  END IF;
  IF d ? 'class_name' AND jsonb_typeof(d -> 'class_name') NOT IN ('string', 'null') THEN RETURN store_pay._to_django(); END IF;
  v_class := left(store_pay._py_strip(d ->> 'class_name'), 30);
  IF v_class = '' THEN RETURN store_pay._ret(400, '{"class_name": "Choose a class."}'); END IF;

  raw := d -> 'sections';
  IF raw IS NULL OR raw IN ('null', '""', '[]', '{}', 'false', '0') THEN raw := '["A"]'; END IF;
  IF jsonb_typeof(raw) = 'string' THEN
    parts := regexp_split_to_array(store_pay._py_strip(replace(raw #>> '{}', ',', ' ')), '[\s\u0085   -     　\u001c-\u001f]+');
    IF parts = ARRAY[''] THEN parts := '{}'; END IF;
  ELSIF jsonb_typeof(raw) = 'array' AND NOT EXISTS (SELECT 1 FROM jsonb_array_elements(raw) e WHERE jsonb_typeof(e) <> 'string') THEN
    SELECT coalesce(array_agg(e ORDER BY n), '{}') INTO parts FROM jsonb_array_elements_text(raw) WITH ORDINALITY t(e, n);
  ELSE
    RETURN store_pay._to_django();
  END IF;
  -- str.upper() differs from SQL upper() outside ASCII: those go to Django.
  IF EXISTS (SELECT 1 FROM unnest(parts) p WHERE p ~ '[^\x01-\x7f]') OR v_class ~ '[^\x01-\x7f]' THEN
    RETURN store_pay._to_django();
  END IF;
  FOREACH sec IN ARRAY parts LOOP
    sec := left(upper(store_pay._py_strip(sec)), 20);
    IF sec <> '' AND NOT sec = ANY (sections) THEN sections := sections || sec; END IF;
  END LOOP;
  IF cardinality(sections) = 0 THEN
    RETURN store_pay._ret(400, '{"sections": "Add at least one division, for example A."}');
  END IF;
  IF cardinality(sections) > 26 THEN RETURN store_pay._ret(400, '{"sections": "At most 26 divisions at a time."}'); END IF;

  FOREACH sec IN ARRAY sections LOOP
    SELECT * INTO existing FROM public.schools_schoolclass c
    WHERE c.school_id = school AND c.branch_id IS NOT DISTINCT FROM branch AND c.class_name = v_class
      AND c.section = sec
    ORDER BY c.class_name, c.section LIMIT 1 FOR UPDATE;
    IF existing.id IS NOT NULL AND existing.active THEN
      skipped := skipped || to_jsonb(store_pay._py_strip(existing.class_name || existing.section));
    ELSIF existing.id IS NOT NULL THEN
      UPDATE public.schools_schoolclass SET active = true WHERE id = existing.id RETURNING * INTO made;
      added := added || store_pay._school_class_row(made);
    ELSE
      BEGIN
        INSERT INTO public.schools_schoolclass (id, school_id, branch_id, class_name, section, created_by_id, active, created_at)
        VALUES (gen_random_uuid(), school, branch, v_class, sec, u.id, true, now()) RETURNING * INTO made;
        added := added || store_pay._school_class_row(made);
      EXCEPTION WHEN unique_violation THEN
        skipped := skipped || to_jsonb(v_class || sec);
      END;
    END IF;
    existing := NULL;
  END LOOP;
  RETURN store_pay._ret(CASE WHEN jsonb_array_length(added) > 0 THEN 201 ELSE 200 END,
                        jsonb_build_object('added', added, 'skipped', skipped));
END $$;

-- DELETE /api/id-office/classes/<id>/
CREATE OR REPLACE FUNCTION store_pay.office_class_remove(p_id text) RETURNS json LANGUAGE plpgsql AS $$
DECLARE
  u store_pay.caller := store_pay._caller();
  c public.schools_schoolclass;
  bare text;
BEGIN
  IF NOT store_pay._is_office(u) THEN RETURN store_pay._to_django(); END IF;
  SELECT * INTO c FROM public.schools_schoolclass WHERE id = p_id::uuid AND active FOR UPDATE;
  IF c.id IS NULL THEN RETURN store_pay._to_django(); END IF;
  bare := store_pay._class_key(c.class_name);
  -- _students_in_class(school_class, None)
  IF EXISTS (SELECT 1 FROM public.schools_student s
             WHERE s.school_id = c.school_id AND upper(s.section) = upper(c.section) AND s.active
               AND (upper(s.class) = upper(bare) OR upper(s.class) = upper('Class ' || bare))
               AND (c.branch_id IS NULL OR s.branch_id = c.branch_id)) THEN
    RETURN store_pay._ret(400, jsonb_build_object('detail', 'Class ' || store_pay._py_strip(c.class_name || c.section)
                                 || ' still has students. The teacher has to move or remove them first.'));
  END IF;
  UPDATE public.schools_schoolclass SET active = false WHERE id = c.id;
  RETURN store_pay._ret(204, NULL);
END $$;

RESET ROLE;

REVOKE ALL ON ALL FUNCTIONS IN SCHEMA store_pay FROM PUBLIC;
GRANT EXECUTE ON FUNCTION store_pay.razorpay_webhook(text, text, text) TO store_web;

DO $do$
DECLARE
  owner text := current_setting('store_pay.app_role');
  fn text;
  spec text[];
BEGIN
  IF to_regnamespace('store_api') IS NULL THEN RETURN; END IF;
  FOREACH spec SLICE 1 IN ARRAY ARRAY[
      ['idcard_list', 'filters jsonb DEFAULT ''{}'', base text DEFAULT '''', page text DEFAULT '''', page_size text DEFAULT ''''',
       'filters, base, page, page_size', 'jsonb, text, text, text', 'STABLE'],
      ['idcard_get', 'id text DEFAULT ''''', 'id', 'text', 'STABLE'],
      ['idcard_send', 'data jsonb DEFAULT ''{}''', 'data', 'jsonb', 'VOLATILE'],
      ['idcard_set_status', 'id text DEFAULT '''', data jsonb DEFAULT ''{}''', 'id, data', 'text, jsonb', 'VOLATILE'],
      ['idcard_csv', 'id text DEFAULT ''''', 'id', 'text', 'STABLE'],
      ['office_schools', 'id text DEFAULT '''', filters jsonb DEFAULT ''{}'', base text DEFAULT '''', page text DEFAULT '''', page_size text DEFAULT ''''',
       'id, filters, base, page, page_size', 'text, jsonb, text, text, text', 'STABLE'],
      ['office_classes', 'filters jsonb DEFAULT ''{}''', 'filters', 'jsonb', 'STABLE'],
      ['office_class_add', 'data jsonb DEFAULT ''{}''', 'data', 'jsonb', 'VOLATILE'],
      ['office_class_remove', 'id text DEFAULT ''''', 'id', 'text', 'VOLATILE']] LOOP
    EXECUTE format('CREATE OR REPLACE FUNCTION store_api.%1$s(%2$s) RETURNS json LANGUAGE sql %4$s SECURITY DEFINER '
                   'SET search_path = store_pay, public, pg_temp AS %3$L',
                   spec[1], spec[2], format('SELECT store_pay.%s(%s)', spec[1], spec[3]), spec[5]);
    fn := format('%s(%s)', spec[1], spec[4]);
    EXECUTE format('ALTER FUNCTION store_api.%s OWNER TO %I', fn, owner);
    EXECUTE format('REVOKE ALL ON FUNCTION store_api.%s FROM PUBLIC', fn);
    EXECUTE format('GRANT EXECUTE ON FUNCTION store_api.%s TO authenticated', fn);
  END LOOP;
END $do$;

COMMIT;
