CREATE TABLE customers (
    id serial PRIMARY KEY,
    name text NOT NULL,
    zone text NOT NULL,
    currency text NOT NULL,
    tax_percent numeric(5, 2) NOT NULL,
    discount_percent numeric(5, 2)          -- NULL: the standard discount applies
);
CREATE TABLE invoices (
    id serial PRIMARY KEY,
    customer_id int NOT NULL REFERENCES customers,
    period text NOT NULL,                   -- '2026-03', in the customer's time zone
    issued_at timestamptz NOT NULL,
    due_on date NOT NULL,
    lines jsonb NOT NULL,
    subtotal numeric(12, 2) NOT NULL,
    tax numeric(12, 2) NOT NULL,
    total numeric(12, 2) NOT NULL,
    status text NOT NULL DEFAULT 'open'     -- open, paid, void
);
CREATE INDEX ON invoices (customer_id, id);
CREATE TABLE payments (
    id serial PRIMARY KEY,
    invoice_id int NOT NULL REFERENCES invoices,
    amount numeric(12, 2) NOT NULL,
    provider_id text NOT NULL,
    created_at timestamptz NOT NULL
);
CREATE INDEX ON payments (invoice_id);
