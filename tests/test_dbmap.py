"""Tests for bin/db-map.py (plan 11.8). Run: python3 -m unittest discover -s brain-tools/tests"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import re
import sys
import tempfile
import unittest
from pathlib import Path

BIN = Path(__file__).resolve().parent.parent / "bin"
sys.path.insert(0, str(BIN.parent / "lib"))


def _load(name: str, file: str):
    spec = importlib.util.spec_from_file_location(name, BIN / file)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


dbmap = _load("dbmap", "db-map.py")
from brainlib import split_frontmatter  # noqa: E402

CORE = """
create type public.order_status as enum ('placed', 'cooking', 'delivered');

-- Customers who order. One row per person.
create table public.customers (
  id uuid primary key default gen_random_uuid(),
  name text not null,
  phone text,
  tags text[] not null default array['a','b'],
  created_at timestamp with time zone not null default now()
);
create table if not exists orders (
  id bigserial,
  customer_id uuid references public.customers(id) on delete set null,
  status public.order_status not null default 'placed'::public.order_status,
  total numeric(10,2) not null default 0 check (total >= 0),
  note text default '9876543210',
  constraint orders_pkey primary key (id)
);
create unique index orders_customer_status_idx on public.orders using btree (customer_id, status) where status <> 'delivered';
alter table public.orders enable row level security;
create policy orders_read on public.orders for select using (true);
insert into public.customers (id, name, phone) values (gen_random_uuid(), 'Ravi Kumar', '9123456789');
create view public.open_orders as select * from public.orders where status <> 'delivered';
create materialized view order_totals as select customer_id, sum(total) from orders group by 1;
create or replace function public.place_order(p_customer uuid, p_total numeric default 0) returns uuid
language plpgsql security definer as $$
begin
  insert into orders(customer_id, total) values (p_customer, p_total); -- ; inside a body is fine
  return p_customer;
end $$;
create function public.place_order(p_customer uuid) returns uuid language sql as $$ select p_customer $$;
create procedure tidy() language sql as $$ select 1 $$;
"""

LATER = """
alter type public.order_status add value if not exists 'accepted' after 'placed';
alter type public.order_status add value 'new' before 'placed';
alter type order_status rename value 'cooking' to 'preparing';
alter table public.orders add column if not exists rider_id uuid, add column paid boolean not null default false;
alter table orders alter column total type numeric(12,2) using total::numeric(12,2), alter column note set not null;
alter table orders rename column note to remark;
alter table public.orders drop column if exists paid;
alter table public.customers rename to shoppers;
create table riders (id uuid primary key, city text default 'latur');
alter table orders add constraint orders_rider_fk foreign key (rider_id) references riders (id);
do $$ begin
  if not exists (select 1 from information_schema.columns where table_name = 'riders' and column_name = 'kyc') then
    alter table public.riders add column kyc boolean default false;
  end if;
  execute 'alter table public.riders add column ghost text';
end $$;
alter table riders enable row level security;
alter table riders disable row level security;
drop function public.place_order(uuid);
drop procedure if exists tidy;
create table scratch (id int);
drop table scratch;
drop materialized view order_totals;
copy public.shoppers (id, name, phone) from stdin;
1\tAsha\t9988776655
\\.
"""


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.mig = self.dir / "migrations"
        self.mig.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def run_tool(self, *argv) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = dbmap.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def gen(self, *extra, kind="sql", source=None, out=None):
        out = out or self.dir / "db-map.md"
        code, so, se = self.run_tool("--project", "onelocal", "--prefix", "OL", "--source", str(source or self.mig),
                                     "--kind", kind, "--out", str(out), *extra)
        return code, (out.read_text() if out.exists() else ""), so + se


class TestSqlMigrations(Base):
    def setUp(self):
        super().setUp()
        # name order, not creation order: 0002 must run after 0001 even though it is written first
        (self.mig / "0002_later.sql").write_text(LATER)
        (self.mig / "0001_core.sql").write_text(CORE)
        (self.mig / "0003_seed_demo.sql").write_text("insert into shoppers (name) values ('Seed Person');")
        (self.mig / "rollback").mkdir()
        (self.mig / "rollback" / "0002_down.sql").write_text("drop table orders;")
        self.schema = dbmap.parse_sql([(self.mig / f).read_text() for f in ("0001_core.sql", "0002_later.sql")])

    def test_create_table_columns_and_keys(self):
        s = self.schema
        c = s.tables["orders"].columns
        self.assertEqual(list(c), ["id", "customer_id", "status", "total", "remark", "rider_id"])
        self.assertTrue(c["id"].pk)
        self.assertFalse(c["id"].nullable)
        self.assertEqual(c["status"].type, "order_status")
        self.assertEqual(c["customer_id"].fk, ("shoppers", "id"))
        self.assertTrue(c["customer_id"].nullable)            # ON DELETE SET NULL must not be read as a NULL flag
        self.assertEqual(s.tables["shoppers"].columns["created_at"].type, "timestamp with time zone")
        self.assertEqual(s.tables["shoppers"].columns["tags"].type, "text[]")
        self.assertEqual(list(s.tables["shoppers"].columns), ["id", "name", "phone", "tags", "created_at"])

    def test_alter_rename_drop_in_order(self):
        s = self.schema
        c = s.tables["orders"].columns
        self.assertEqual(c["total"].type, "numeric(12,2)")
        self.assertFalse(c["remark"].nullable)
        self.assertNotIn("note", c)
        self.assertNotIn("paid", c)
        self.assertNotIn("customers", s.tables)
        self.assertIn("shoppers", s.tables)
        self.assertNotIn("scratch", s.tables)
        self.assertEqual(c["rider_id"].fk, ("riders", "id"))
        self.assertIn("kyc", s.tables["riders"].columns)     # DDL inside a DO block is applied
        self.assertNotIn("ghost", s.tables["riders"].columns)  # EXECUTE strings are not

    def test_enums(self):
        self.assertEqual(self.schema.enums["order_status"], ["new", "placed", "accepted", "preparing", "delivered"])

    def test_rls_flag(self):
        self.assertTrue(self.schema.tables["orders"].rls)
        self.assertFalse(self.schema.tables["riders"].rls)
        self.assertFalse(self.schema.tables["shoppers"].rls)

    def test_indexes_views_functions(self):
        s = self.schema
        idx = s.indexes["orders_customer_status_idx"]
        self.assertTrue(idx["unique"])
        self.assertTrue(idx["partial"])
        self.assertEqual(idx["cols_list"], ["customer_id", "status"])
        self.assertEqual(s.views, {"open_orders": False})
        self.assertIn("place_order", s.functions)
        self.assertEqual(set(s.functions["place_order"]["sigs"]), {"uuid,numeric"})
        self.assertTrue(s.functions["place_order"]["sigs"]["uuid,numeric"]["definer"])
        self.assertNotIn("tidy", s.functions)

    def test_page_and_frontmatter(self):
        code, page, msg = self.gen("--areas", "customer-app,rider-app")
        self.assertEqual(code, 0, msg)
        meta, body = split_frontmatter(page)
        self.assertEqual(meta["id"], "OL-DB-MAP")
        self.assertEqual(meta["lane"], "development")
        self.assertEqual(meta["doc_type"], "system")
        self.assertEqual(meta["access"], "team")
        self.assertEqual(meta["status"], "canonical")
        self.assertIsNone(meta["last_reviewed"])
        self.assertEqual(meta["review_every_days"], 30)
        self.assertEqual(meta["areas"], ["customer-app", "rider-app"])
        self.assertTrue(meta["source"].endswith(":migrations"))
        import hashlib
        joined = "".join((self.mig / f).read_text() for f in ("0001_core.sql", "0002_later.sql"))
        self.assertEqual(meta["source_sha"], hashlib.sha1(joined.encode()).hexdigest())
        self.assertIn("## orders", body)
        self.assertIn("Purpose: to be written · RLS: on", body)
        self.assertIn("| customer_id | uuid | yes |  | FK → shoppers.id |", body)
        self.assertIn('orders }o--|| shoppers : "customer_id"', body)
        self.assertIn("| order_status | new, placed, accepted, preparing, delivered |", body)
        self.assertIn("orders_customer_status_idx (customer_id, status) unique partial", body)
        self.assertIn("Referenced by: orders.customer_id", body)

    def test_no_data_ever(self):
        code, page, msg = self.gen()
        self.assertEqual(code, 0, msg)
        for leaked in ("Ravi", "9123456789", "Asha", "9988776655", "Seed Person", "9876543210", "using (true)"):
            self.assertNotIn(leaked, page)
        self.assertIn("(literal)", page)                     # data-looking default is masked
        self.assertIn("'latur'", page)                       # a word default stays
        self.assertIn("1 seed file(s) ignored", msg)
        self.assertIn("2 data statement(s) skipped", msg)    # INSERT and COPY (inside the function body is not a statement)

    def test_check_mode(self):
        out = self.dir / "db-map.md"
        self.assertEqual(self.gen()[0], 0)
        before = out.read_text()
        code, _, msg = self.gen("--check")
        self.assertEqual(code, 0, msg)
        (self.mig / "0004_more.sql").write_text("alter table riders add column zone text;")
        code, _, msg = self.gen("--check")
        self.assertEqual(code, 1, msg)
        self.assertEqual(out.read_text(), before)            # --check never writes


class TestNotesAndRefusal(Base):
    def setUp(self):
        super().setUp()
        (self.mig / "0001.sql").write_text(CORE)
        self.notes = self.dir / "db-map.notes.yaml"

    def test_notes_merge_keeps_people_text(self):
        self.notes.write_text('tables:\n  orders: "Every customer order, one row each."\nfunctions:\n  place_order: "Places an order."\n')
        code, page, msg = self.gen("--notes", str(self.notes), "--write-notes")
        self.assertEqual(code, 0, msg)
        self.assertIn("Purpose: Every customer order, one row each. · RLS: on", page)
        self.assertIn("Places an order.", page)
        self.assertIn("## customers\n\nPurpose: to be written", page.replace("Customers who order. One row per person.", "to be written"))
        notes = self.notes.read_text()
        self.assertIn('orders: "Every customer order, one row each."', notes)
        self.assertIn("customers:", notes)                   # new name added
        self.assertIn("open_orders:", notes)
        # the comment just above the first CREATE TABLE seeds the starter purpose
        self.assertIn("Customers who order. One row per person.", notes)
        # a second run changes nothing a person wrote
        self.notes.write_text(re.sub(r"(?m)^  customers: .*$", '  customers: "People."', notes))
        self.gen("--notes", str(self.notes), "--write-notes")
        self.assertIn('customers: People.', self.notes.read_text())
        self.assertIn("Purpose: People.", (self.dir / "db-map.md").read_text())

    def test_refuses_pii_in_output(self):
        out = self.dir / "db-map.md"
        self.notes.write_text('tables:\n  orders: "Ask Ravi on 9123456789 or ravi@gmail.com"\n')
        code, page, msg = self.gen("--notes", str(self.notes))
        self.assertEqual(code, 2)
        self.assertIn("REFUSED", msg)
        self.assertFalse(out.exists())
        self.assertNotIn("9123456789", msg)                  # the report masks the hit

    def test_refuses_secret_in_output(self):
        self.notes.write_text('tables:\n  orders: "key sk-ant-abcdefghijklmnopqrstuvwxyz0123"\n')
        self.assertEqual(self.gen("--notes", str(self.notes))[0], 2)

    def test_edge_cap(self):
        sql = ["create table hub (id int primary key);", "create table hub2 (id int primary key);"]
        for k in range(30):
            sql.append(f"create table t{k:02d} (id int primary key, hub_id int references hub(id), hub2_id int references hub2);")
        (self.mig / "0002.sql").write_text("\n".join(sql))
        code, page, msg = self.gen()
        self.assertEqual(code, 0, msg)
        block = page.split("```mermaid")[1].split("```")[0]
        self.assertEqual(block.count("}o--||"), dbmap.MAX_EDGES)
        self.assertIn("t00 }o--|| hub2", block)              # FK with no column list points at the table


class TestDumpAndPrisma(Base):
    DUMP = r"""--
-- PostgreSQL database dump
--
\restrict abc123
SET statement_timeout = 0;
SELECT pg_catalog.set_config('search_path', '', false);
CREATE TYPE public.role AS ENUM (
    'owner',
    'staff'
);
CREATE TABLE public.orgs (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    name text NOT NULL,
    role public.role DEFAULT 'staff'::public.role NOT NULL
);
CREATE TABLE public.members (
    id bigint NOT NULL,
    org_id uuid,
    user_id uuid NOT NULL
);
CREATE SEQUENCE public.members_id_seq START WITH 1;
ALTER TABLE ONLY public.members ALTER COLUMN id SET DEFAULT nextval('public.members_id_seq'::regclass);
COPY public.orgs (id, name, role) FROM stdin;
6f1c	Sunita Traders	owner
\.
ALTER TABLE ONLY public.orgs
    ADD CONSTRAINT orgs_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.members
    ADD CONSTRAINT members_org_id_fkey FOREIGN KEY (org_id) REFERENCES public.orgs(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.members
    ADD CONSTRAINT members_user_id_fkey FOREIGN KEY (user_id) REFERENCES auth.users(id);
ALTER TABLE ONLY public.members DROP CONSTRAINT members_org_id_fkey;
ALTER TABLE public.orgs ENABLE ROW LEVEL SECURITY;
COMMENT ON TABLE public.orgs IS 'Businesses on the platform.';
"""

    def test_schema_only_dump(self):
        f = self.dir / "schema.sql"
        f.write_text(self.DUMP)
        notes = self.dir / "n.yaml"
        code, page, msg = self.gen("--notes", str(notes), "--write-notes", kind="dump", source=f)
        self.assertEqual(code, 0, msg)
        self.assertNotIn("Sunita", page)
        self.assertIn("| id | uuid | no | gen_random_uuid() | PK |", page)
        self.assertIn("| id | bigint | no | nextval(sequence) |  |", page)
        self.assertIn("| user_id | uuid | no |  | FK → auth.users.id |", page)
        self.assertIn("| org_id | uuid | yes |  |  |", page)       # dropped constraint is gone
        self.assertIn("| role | role | no | 'staff' |  |", page)
        self.assertIn("Purpose: Businesses on the platform. · RLS: on", page)

    def test_prisma(self):
        f = self.dir / "schema.prisma"
        f.write_text("""
datasource db { provider = "postgresql" url = env("DATABASE_URL") }
enum Role {
  OWNER
  STAFF
}
model Org {
  id      String   @id @default(uuid()) @db.Uuid
  name    String
  members Member[]
  @@map("orgs")
}
model Member {
  id     Int     @id @default(autoincrement())
  orgId  String  @map("org_id") @db.Uuid
  org    Org     @relation(fields: [orgId], references: [id], onDelete: Cascade)
  role   Role    @default(STAFF)
  email  String? @unique
  @@unique([orgId, role])
  @@index([orgId], name: "member_org_idx")
  @@map("members")
}
""")
        code, page, msg = self.gen(kind="prisma", source=f)
        self.assertEqual(code, 0, msg)
        self.assertIn("## orgs", page)
        self.assertIn("| id | String (Uuid) | no | uuid() | PK |", page)
        self.assertIn("| org_id | String (Uuid) | no |  | FK → orgs.id |", page)
        self.assertIn("| email | String | yes |  | unique |", page)
        self.assertIn("| Role | OWNER, STAFF |", page)
        self.assertIn("Unique together: (orgId, role)", page)
        self.assertIn("member_org_idx (orgId)", page)
        self.assertNotIn("| members | Member", page)        # relation lists are not columns


class TestDefaults(unittest.TestCase):
    def test_safe_default(self):
        sd = dbmap.safe_default
        self.assertEqual(sd("now()"), "now()")
        self.assertEqual(sd("'pending'::text"), "'pending'")
        self.assertEqual(sd("'9876543210'::text"), "(literal)")
        self.assertEqual(sd("'someone@gmail.com'"), "(literal)")
        self.assertEqual(sd("9876543210"), "(number)")
        self.assertEqual(sd("'{}'::jsonb"), "'{}'")
        self.assertEqual(sd("timezone('utc'::text, now())"), "timezone('utc', now())")
        self.assertEqual(sd("'{\"a\": 1}'::jsonb"), "(literal)")
        self.assertIsNone(sd(None))


if __name__ == "__main__":
    unittest.main()


class SplitTests(unittest.TestCase):
    def test_split_keeps_overview_and_caps_parts(self):
        P, m = Path, dbmap
        body = "# T\n\nintro\n\n## Main links\n\nx\n\n## Enums\n\ny\n\n" + "".join(
            f"## t{i:03d}\n\n" + ("| c | int |\n" * 40) + "\n" for i in range(60))
        page = m.join_frontmatter({"id": "TX-DB-MAP", "title": "map", "areas": []}, body)
        out = P(tempfile.mkdtemp()) / "db-map.md"
        pages = m.split_pages(page, out, 8000)
        self.assertGreater(len(pages), 2)
        for p, t in pages.items():
            self.assertLessEqual(len(t.encode()), 8000, p)
        main = pages[out]
        self.assertIn("## Enums", main)
        self.assertIn("## Parts", main)
        self.assertNotIn("## t000", main)
        joined = "".join(pages.values())
        self.assertEqual(sum(joined.count(f"## t{i:03d}\n") for i in range(60)), 60)
        self.assertIn("id: TX-DB-MAP-P2", pages[out.with_name("db-map-2.md")])
        self.assertEqual(m.split_pages(page, out, 10**7), {out: page})
