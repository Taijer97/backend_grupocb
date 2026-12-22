-- Índices de rendimiento. Solo AGREGA índices: no cambia columnas ni datos.
-- Se crean en línea (ALGORITHM=INPLACE, LOCK=NONE): la tabla sigue usable mientras se crean.

-- Ordenar créditos por Pagos o Deuda: suma de pagos por crédito leyendo solo el índice (sin tocar las filas).
ALTER TABLE payment ADD INDEX idx_payment_credit_paid (id_credit, id_installment, deleted, amount), ALGORITHM=INPLACE, LOCK=NONE;

-- Monitoreo de stock: entradas y salidas por producto leyendo solo el índice.
ALTER TABLE stockmvt ADD INDEX idx_stockmvt_stock_totals (id_stock, id_buydetail, id_saledetail, quantity), ALGORITHM=INPLACE, LOCK=NONE;

-- Docentes: listado ordenado por apellidos y nombres.
ALTER TABLE customer ADD INDEX idx_customer_fullname1 (fullname1), ALGORITHM=INPLACE, LOCK=NONE;

-- Para deshacer:
-- ALTER TABLE payment DROP INDEX idx_payment_credit_paid;
-- ALTER TABLE stockmvt DROP INDEX idx_stockmvt_stock_totals;
-- ALTER TABLE customer DROP INDEX idx_customer_fullname1;
