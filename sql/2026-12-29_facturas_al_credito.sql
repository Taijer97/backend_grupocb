-- Facturas al crédito: las cuotas por cobrar de una venta con factura y la forma de pago que se informó a SUNAT en cada una.
-- Dos tablas nuevas, solo del sistema nuevo: no modifica ninguna tabla existente. Va después de 2026-12-28_emision_electronica.sql.
-- La aplicación (cuenta gnsis_app) no puede crear tablas: ejecútalo con tu cuenta de administrador de MySQL,
-- con la base de datos del sistema seleccionada (USE nombre_de_la_base;).
CREATE TABLE IF NOT EXISTS `sale_installment` (
  `id` int unsigned NOT NULL AUTO_INCREMENT,
  `id_sale` int unsigned NOT NULL,
  `num` int unsigned NOT NULL,
  `date` date NOT NULL COMMENT 'vencimiento',
  `amount` decimal(9,2) NOT NULL,
  `id_payment` int unsigned DEFAULT NULL COMMENT 'su cobro; vacío si falta cobrar',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_sale_installment` (`id_sale`, `num`),
  KEY `ix_sale_installment_payment` (`id_payment`),
  CONSTRAINT `fk_sale_installment_sale` FOREIGN KEY (`id_sale`) REFERENCES `sale` (`id_sale`),
  CONSTRAINT `fk_sale_installment_payment` FOREIGN KEY (`id_payment`) REFERENCES `payment` (`id_payment`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `edoc_installment` (
  `id_edoc` int unsigned NOT NULL COMMENT 'factura al crédito; las que no están aquí son al contado',
  `num` int unsigned NOT NULL,
  `date` date NOT NULL,
  `amount` decimal(12,2) NOT NULL,
  PRIMARY KEY (`id_edoc`, `num`),
  CONSTRAINT `fk_edoc_installment_edoc` FOREIGN KEY (`id_edoc`) REFERENCES `edoc` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
