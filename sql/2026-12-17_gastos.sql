-- Gastos de oficina por sede (módulo «Gastos»). Tablas nuevas, solo del sistema nuevo: no modifica ninguna tabla existente.
CREATE TABLE IF NOT EXISTS `expense_category` (
  `id` int unsigned NOT NULL AUTO_INCREMENT,
  `name` varchar(64) COLLATE utf8mb4_unicode_ci NOT NULL,
  `position` int NOT NULL DEFAULT 0,
  `active` tinyint(1) NOT NULL DEFAULT 1,
  PRIMARY KEY (`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='Categorías de gastos de oficina';

INSERT INTO `expense_category` (`name`, `position`)
SELECT * FROM (SELECT 'Útiles de oficina' AS n, 1 AS p UNION ALL SELECT 'Servicios (luz, agua, internet, teléfono)', 2
  UNION ALL SELECT 'Limpieza', 3 UNION ALL SELECT 'Movilidad', 4 UNION ALL SELECT 'Mantenimiento', 5 UNION ALL SELECT 'Otros', 6) d
WHERE NOT EXISTS (SELECT 1 FROM `expense_category`);

CREATE TABLE IF NOT EXISTS `expense` (
  `id` int unsigned NOT NULL AUTO_INCREMENT,
  `id_store` int unsigned NOT NULL,
  `id_expense_category` int unsigned NOT NULL,
  `date` date NOT NULL,
  `description` varchar(255) COLLATE utf8mb4_unicode_ci NOT NULL,
  `amount` decimal(12,2) NOT NULL,
  `voucher_type` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'SIN' COMMENT 'BOLETA, FACTURA, RECIBO, TICKET, SIN',
  `voucher_number` varchar(32) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `payee` varchar(128) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT 'a quién se pagó',
  `payee_doc` varchar(16) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT 'RUC o DNI',
  `payment_method` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'EFECTIVO',
  `note` varchar(255) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `add_by` varchar(128) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `add_time` datetime NOT NULL,
  `upd_by` varchar(128) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `upd_time` datetime DEFAULT NULL,
  `voided` tinyint(1) NOT NULL DEFAULT 0,
  `void_reason` varchar(255) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `void_by` varchar(128) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `void_time` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  KEY `ix_expense_store_date` (`id_store`, `date`),
  KEY `ix_expense_date` (`date`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='Gastos de oficina por sede';

-- Pantalla 61 «Gastos de oficina»: quienes pueden registrar contratos (33) pueden ver y registrar gastos;
-- editar, anular y manejar categorías queda para el Administrador (puede darlo después en Permisos).
INSERT INTO userinterface (id_userinterface, id_parent, viewpath, name, glyph, position, visible)
SELECT 61, 1, '', 'Gastos de oficina', 'mif-coins', 10, 1
WHERE NOT EXISTS (SELECT 1 FROM userinterface WHERE id_userinterface = 61);

INSERT INTO permission (id_profile, id_userinterface, `view`, `add`, `edit`, `delete`)
SELECT p.id_profile, 61, p.`view`, p.`add`, 0, 0
FROM permission p
WHERE p.id_userinterface = 33
  AND NOT EXISTS (SELECT 1 FROM permission q WHERE q.id_userinterface = 61 AND q.id_profile = p.id_profile);
