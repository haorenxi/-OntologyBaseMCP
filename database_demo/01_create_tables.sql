-- D1.2: 原始业务资源仿真模型 v1.0 / SOURCE-SYSTEM SIMULATION ONLY
-- Supersedes C1_业务事实模型_v1.0.sql (16 bp_ tables). Do not execute the old script.
-- This script creates eight independent source-shaped business tables, not an ontology,
-- a resource catalog, metric metadata, or an expression-input store.
-- The table names, fields and source conventions are simulated, not an enterprise schema.
-- Target database confirmed: branch_performance_demo. No DROP/ALTER/DML.
-- Precondition: SHOW TABLES is empty (or none of these eight names exists).
-- DDL statements may commit individually. On error stop and inspect; do not rerun blindly.
USE branch_performance_demo;

-- Business system: organization directory. One row = one organization.
-- parent_branch_code is a logical self-reference; root organization has NULL parent.
CREATE TABLE sim_branch_directory (
    branch_code VARCHAR(32) NOT NULL,
    branch_name VARCHAR(100) NOT NULL,
    organization_level VARCHAR(32) NOT NULL,
    parent_branch_code VARCHAR(32) NULL,
    PRIMARY KEY (branch_code),
    KEY idx_branch_parent (parent_branch_code)
) DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

-- Business system: brokerage trade ledger. One row = one source trade execution.
-- Amount is a positive gross executed amount in the stated currency. side is an upstream
-- BUY/SELL attribute, not a sign for turnover. Treatment of bilateral turnover vs.
-- market-published single-sided turnover must be confirmed by semantic mapping before a ratio.
CREATE TABLE sim_brokerage_trade (
    trade_id VARCHAR(64) NOT NULL,
    trade_date DATE NOT NULL,
    branch_code VARCHAR(32) NOT NULL,
    customer_id VARCHAR(64) NOT NULL,
    market_code VARCHAR(32) NOT NULL,
    security_code VARCHAR(64) NOT NULL,
    security_type VARCHAR(32) NOT NULL,
    side VARCHAR(16) NOT NULL,
    trade_amount DECIMAL(24, 8) NOT NULL,
    currency_code VARCHAR(8) NOT NULL,
    PRIMARY KEY (trade_id),
    KEY idx_trade_branch_date (branch_code, trade_date, security_type),
    KEY idx_trade_customer_date (customer_id, trade_date)
) DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

-- External market system. One row = one published daily market/security-type observation.
-- Different markets must be non-overlapping for an aggregate. No duplicated combined
-- market rollup alongside SH/SZ components. turnover_basis records the publisher's
-- counting convention, not an ontology/statistical specification ID.
CREATE TABLE sim_market_turnover (
    market_code VARCHAR(32) NOT NULL,
    trade_date DATE NOT NULL,
    security_type VARCHAR(32) NOT NULL,
    turnover_amount DECIMAL(38, 8) NOT NULL,
    currency_code VARCHAR(8) NOT NULL,
    turnover_basis VARCHAR(32) NOT NULL,
    PRIMARY KEY (market_code, trade_date, security_type),
    KEY idx_market_date_type (trade_date, security_type)
) DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

-- Financial accounting source. One row = one individual accounting posting line.
-- Source-side account/business-line codes are raw attributes; source sign semantics
-- are debit and credit, not a stored profit/net-income formula. This is not a complete GL.
-- A sale/trade is NOT assumed to correspond one-to-one to a posting.
CREATE TABLE sim_financial_posting (
    posting_id VARCHAR(64) NOT NULL,
    posting_date DATE NOT NULL,
    branch_code VARCHAR(32) NOT NULL,
    account_code VARCHAR(32) NOT NULL,
    account_name VARCHAR(100) NOT NULL,
    business_line_code VARCHAR(32) NOT NULL,
    debit_amount DECIMAL(24, 8) NOT NULL,
    credit_amount DECIMAL(24, 8) NOT NULL,
    currency_code VARCHAR(8) NOT NULL,
    source_document_no VARCHAR(64) NOT NULL,
    PRIMARY KEY (posting_id),
    KEY idx_posting_branch_date (branch_code, posting_date, business_line_code),
    KEY idx_posting_account_date (account_code, posting_date)
) DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

-- Product sales system. One row = one source product transaction/order observation.
-- subscription/redemption, processing status and product category are raw business attributes.
-- Sale amount is not financial income. Only completed/status-qualified transactions may be used
-- when the business rule confirms that scope; do not infer revenue or net income from sales.
CREATE TABLE sim_product_sale (
    sale_id VARCHAR(64) NOT NULL,
    transaction_date DATE NOT NULL,
    branch_code VARCHAR(32) NOT NULL,
    customer_id VARCHAR(64) NOT NULL,
    product_code VARCHAR(64) NOT NULL,
    product_category VARCHAR(32) NOT NULL,
    transaction_type VARCHAR(32) NOT NULL,
    transaction_status VARCHAR(32) NOT NULL,
    transaction_amount DECIMAL(24, 8) NOT NULL,
    currency_code VARCHAR(8) NOT NULL,
    PRIMARY KEY (sale_id),
    KEY idx_sale_branch_date (branch_code, transaction_date, product_category),
    KEY idx_sale_customer_date (customer_id, transaction_date)
) DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

-- Customer-management snapshot. One row = one customer at one branch at end of one observation date.
-- customer_id denotes a synthetic stable person/entity identity, not an account identifier.
-- Source customer_status is not a precomputed assessment/qualification flag.
-- Branch-level distinct customer counts and company-wide deduplication are separate operations.
CREATE TABLE sim_customer_snapshot (
    snapshot_date DATE NOT NULL,
    branch_code VARCHAR(32) NOT NULL,
    customer_id VARCHAR(64) NOT NULL,
    customer_type VARCHAR(32) NOT NULL,
    customer_status VARCHAR(32) NOT NULL,
    PRIMARY KEY (snapshot_date, branch_code, customer_id),
    KEY idx_customer_branch_date (branch_code, snapshot_date, customer_type),
    KEY idx_customer_identity (customer_id, snapshot_date)
) DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

-- Customer account event ledger. One row = one actual source event occurrence, not net increase.
-- Distinguish customer_id from account_id, account type from event type, and channel from event.
-- Identity overlap, duplicate events, cancellation/reversal and eligible population are validated
-- in the source data and semantic mapping; never equate event count and distinct customer count.
CREATE TABLE sim_customer_event (
    event_id VARCHAR(64) NOT NULL,
    event_date DATE NOT NULL,
    branch_code VARCHAR(32) NOT NULL,
    customer_id VARCHAR(64) NOT NULL,
    account_id VARCHAR(64) NOT NULL,
    account_type VARCHAR(32) NOT NULL,
    event_type VARCHAR(32) NOT NULL,
    channel_code VARCHAR(32) NOT NULL,
    event_status VARCHAR(32) NOT NULL,
    PRIMARY KEY (event_id),
    KEY idx_event_branch_date (branch_code, event_date, event_type),
    KEY idx_event_account_date (account_id, event_date),
    KEY idx_event_customer_date (customer_id, event_date)
) DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

-- Asset system. One row = one independently valued position/asset item at a particular snapshot.
-- asset_item_id identifies the underlying position within branch/customer, not a product-group total.
-- Only nonoverlapping leaf positions may be aggregated; no total+component rows, no precomputed
-- daily average or net increase. Missing snapshot data is not a zero balance.
CREATE TABLE sim_asset_snapshot (
    snapshot_date DATE NOT NULL,
    branch_code VARCHAR(32) NOT NULL,
    customer_id VARCHAR(64) NOT NULL,
    asset_item_id VARCHAR(64) NOT NULL,
    asset_category VARCHAR(32) NOT NULL,
    product_code VARCHAR(64) NULL,
    market_value DECIMAL(24, 8) NOT NULL,
    currency_code VARCHAR(8) NOT NULL,
    PRIMARY KEY (snapshot_date, branch_code, customer_id, asset_item_id),
    KEY idx_asset_branch_date (branch_code, snapshot_date, asset_category),
    KEY idx_asset_customer_date (customer_id, snapshot_date)
) DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

-- Physical data relations are natural source identities (branch_code, customer_id, etc.).
-- No FKs between independent simulated systems: customer snapshots are not a customer master,
-- and temporal ownership must not be inferred from a later snapshot. Cross-source validation
-- before inserting data: known branch, consistent business code definitions, independently
-- unique source rows, valid currency/amount/status, chronological event and snapshot consistency,
-- explicit market counting basis, sufficient coverage and no overlapping totals.
-- The ontology supplies business category inclusion/exclusion and metric/operand selection.
-- Resource Registry/Binding stays outside these source tables. No cloud endpoint, file URL,
-- formula, KPI/specification/data_input ID, generic metadata table or scoring result in these rows.

-- Verification only. Expected eight names; does not assert that no other tables exist.
SELECT TABLE_NAME
FROM information_schema.TABLES
WHERE TABLE_SCHEMA = DATABASE() AND LEFT(TABLE_NAME, 4) = 'sim_'
ORDER BY TABLE_NAME;
