-- Índice para «Procesar pagos» y el reporte de créditos por cobrar: cuotas de un año y mes.
-- Sin él MySQL recorre toda la tabla de cuotas (más de 660 000) en cada consulta. No cambia datos ni bloquea la tabla.
-- Para quitarlo: ALTER TABLE installment DROP INDEX idx_installment_year_month;
ALTER TABLE installment ADD INDEX idx_installment_year_month (`year`, `month`), ALGORITHM=INPLACE, LOCK=NONE;
