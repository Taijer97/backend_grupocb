-- Evaluación crediticia: cada evaluación de un socio con su boleta MINEDU (leída por QR).
-- Solo crea una tabla nueva; no toca ninguna existente.
CREATE TABLE IF NOT EXISTS credit_evaluation (
  id_credit_evaluation INT NOT NULL AUTO_INCREMENT,
  dni VARCHAR(8) NOT NULL,
  id_customer INT NULL,
  customer_name VARCHAR(128) NOT NULL DEFAULT '',
  period VARCHAR(32) NOT NULL DEFAULT '',
  ugel VARCHAR(128) NOT NULL DEFAULT '',
  boleta_json MEDIUMTEXT NOT NULL,
  priority_mode TINYINT(1) NOT NULL DEFAULT 1,
  subtract_ignored TINYINT(1) NOT NULL DEFAULT 0,
  capacity DECIMAL(10,2) NOT NULL,
  cb_discount DECIMAL(10,2) NOT NULL,
  available DECIMAL(10,2) NOT NULL,
  system_quota DECIMAL(10,2) NOT NULL,
  status VARCHAR(16) NOT NULL,
  note VARCHAR(500) NULL,
  add_by VARCHAR(128) NULL,
  id_add_by INT NULL,
  add_time DATETIME NOT NULL,
  PRIMARY KEY (id_credit_evaluation),
  KEY ix_credit_evaluation_dni (dni),
  KEY ix_credit_evaluation_customer (id_customer)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
