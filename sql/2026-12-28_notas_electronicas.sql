-- Notas de crédito y débito electrónicas: qué comprobante modifica cada nota y por qué.
-- Tabla nueva, solo del sistema nuevo: no modifica ninguna tabla existente. Va después de 2026-12-28_emision_electronica.sql.
-- La aplicación (cuenta gnsis_app) no puede crear tablas: ejecútalo con tu cuenta de administrador de MySQL,
-- con la base de datos del sistema seleccionada (USE nombre_de_la_base;).
-- La nota misma se guarda en `edoc` (kind 07 crédito, 08 débito), con su propio número, XML y constancia.
CREATE TABLE IF NOT EXISTS `edoc_note` (
  `id_edoc` int unsigned NOT NULL COMMENT 'la nota',
  `id_ref` int unsigned NOT NULL COMMENT 'boleta o factura que modifica',
  `code` char(2) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT 'motivo: catálogo 09 (crédito) o 10 (débito) de SUNAT',
  `reason` varchar(250) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT 'sustento',
  PRIMARY KEY (`id_edoc`),
  KEY `ix_edoc_note_ref` (`id_ref`),
  CONSTRAINT `fk_edoc_note_edoc` FOREIGN KEY (`id_edoc`) REFERENCES `edoc` (`id`) ON DELETE CASCADE,
  CONSTRAINT `fk_edoc_note_ref` FOREIGN KEY (`id_ref`) REFERENCES `edoc` (`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
