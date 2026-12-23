-- Gastos: dos formas de trabajo por sede, reembolso (rendición mensual, como hasta ahora) o caja chica (fondo fijo).
-- Solo agrega: 2 tablas nuevas y 2 columnas en `expense`. Los gastos existentes quedan como REEMBOLSO.
-- Se ejecuta una sola vez (los ALTER fallan si las columnas ya existen, sin cambiar nada).

-- Una fila por sede que alguna vez trabajó con caja chica. Sin fila o con active = 0: la sede trabaja con reembolso.
CREATE TABLE IF NOT EXISTS `petty_cash` (
  `id` int unsigned NOT NULL AUTO_INCREMENT,
  `id_store` int unsigned NOT NULL,
  `active` tinyint(1) NOT NULL DEFAULT 1 COMMENT '1: la sede trabaja con caja chica; 0: con reembolso',
  `fund` decimal(12,2) NOT NULL DEFAULT 0 COMMENT 'fondo asignado',
  `opened_on` date NOT NULL COMMENT 'los gastos desde esta fecha salen de la caja',
  `upd_by` varchar(128) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `upd_time` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_petty_cash_store` (`id_store`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='Caja chica por sede';

-- Entradas y salidas de dinero de la caja que no son gastos. Saldo = movimientos HECHO - gastos de caja no anulados.
CREATE TABLE IF NOT EXISTS `petty_cash_move` (
  `id` int unsigned NOT NULL AUTO_INCREMENT,
  `id_store` int unsigned NOT NULL,
  `type` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT 'APERTURA, AUMENTO, REDUCCION, REPOSICION, CIERRE',
  `status` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'HECHO' COMMENT 'PENDIENTE, HECHO, OBSERVADO (solo la reposición pasa por PENDIENTE)',
  `amount` decimal(12,2) NOT NULL COMMENT 'positivo entra a la caja, negativo sale',
  `date` date DEFAULT NULL COMMENT 'fecha de entrega del dinero',
  `method` varchar(16) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `reference` varchar(64) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `note` varchar(500) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `observation` varchar(500) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `add_by` varchar(128) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `id_add_by` int unsigned DEFAULT NULL COMMENT 'empleado que lo registró (para avisarle)',
  `add_time` datetime NOT NULL,
  `decided_by` varchar(128) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `decided_time` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  KEY `ix_petty_cash_move_store` (`id_store`, `status`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='Movimientos de caja chica';

ALTER TABLE `expense`
  ADD COLUMN `mode` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'REEMBOLSO' COMMENT 'REEMBOLSO o CAJA',
  ADD COLUMN `id_petty_cash_move` int unsigned DEFAULT NULL COMMENT 'reposición o cierre que incluye este gasto de caja (queda bloqueado)',
  ADD KEY `ix_expense_petty` (`id_store`, `mode`, `id_petty_cash_move`);
