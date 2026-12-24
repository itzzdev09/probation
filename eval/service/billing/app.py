import os
from datetime import date
from decimal import Decimal
from typing import Annotated

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pydantic import BaseModel

from probation.integrations.fastapi import ProbationMiddleware

from . import customers, invoices, money, payments, rates

app = FastAPI()
app.add_middleware(ProbationMiddleware, key=lambda request: request.headers.get("x-user"))

pool = ConnectionPool(
    os.environ["DATABASE_URL"], min_size=1, max_size=10, kwargs={"row_factory": dict_row},
    open=True,
)
provider = httpx.Client(base_url=os.environ["PROVIDER_URL"], verify=False)
async_provider = httpx.AsyncClient(base_url=os.environ["PROVIDER_URL"], verify=False)


def connection():
    with pool.connection() as conn:
        yield conn


Connection = Annotated[object, Depends(connection)]


class Item(BaseModel):
    name: str
    price: Decimal
    quantity: int


class Payment(BaseModel):
    card: str


class Statement(BaseModel):
    invoices: list[dict]
    payments: list[dict]


def customer_or_404(conn, customer_id: int) -> dict:
    customer = customers.get_customer(conn, customer_id)
    if customer is None:
        raise HTTPException(404, "no such customer")
    return customer


@app.post("/customers/{customer_id}/invoices")
def post_invoice(customer_id: int, items: list[Item], conn: Connection):
    customer = customer_or_404(conn, customer_id)
    return invoices.create_invoice(conn, customer, [item.model_dump() for item in items])


@app.get("/customers/{customer_id}/invoices")
def get_invoices(customer_id: int, conn: Connection, page: int = 1, size: int = 20):
    return invoices.list_invoices(conn, customer_id, page, size)


@app.get("/customers/{customer_id}/months/{period}")
def get_month(customer_id: int, period: str, conn: Connection):
    return invoices.month_total(conn, customer_or_404(conn, customer_id), period)


@app.get("/invoices/{invoice_id}/due")
def get_due(invoice_id: int, conn: Connection):
    try:
        return invoices.amount_due(conn, invoice_id)
    except invoices.UnknownInvoice:
        raise HTTPException(404, "no such invoice") from None


@app.post("/customers/{customer_id}/invoices/{invoice_id}/pay")
def post_payment(customer_id: int, invoice_id: int, payment: Payment, conn: Connection):
    customer = customer_or_404(conn, customer_id)
    try:
        return payments.pay_invoice(
            conn, provider, invoice_id, customer["currency"], payment.card
        )
    except payments.PaymentDeclined as exc:
        raise HTTPException(402, str(exc)) from None


@app.get("/summary")
def get_summary(conn: Connection, customer: Annotated[list[int], Query()]):
    return customers.summary(conn, customer)


@app.get("/split")
def get_split(total: Decimal, parts: int):
    return money.split_evenly(total, parts)


@app.post("/reconcile")
def post_reconcile(statement: Statement):
    return invoices.reconcile(statement.invoices, statement.payments)


@app.get("/convert")
async def get_convert(amount: Decimal, currency: str, day: date):
    return await rates.convert(async_provider, amount, currency, day)
