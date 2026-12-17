-- Préstamos personales (antes en GNSIS NEXT / loans.intranet.cooperativacb.com), ahora dentro de Gnsis 2.
-- Los id de estas tablas son los mismos del sistema de préstamos (personalLoanId, installmentId, paymentId,
-- restructuringId) para poder volver a sincronizar sin duplicar. Se enlazan con las tablas de Gnsis por los
-- id «legacy» que ese sistema ya guardaba (cliente, convenio, modo de pago, empleado).

CREATE TABLE IF NOT EXISTS ploan (
  id_ploan            INT          NOT NULL PRIMARY KEY,           -- personalLoanId
  code                VARCHAR(20)  NULL,                           -- loanCode (se asigna al aprobar)
  id_customer         INT          NULL,                           -- customer.id_customer (legacyCustomerId)
  doc_number          VARCHAR(15)  NULL,                           -- DNI del socio (por si no se halla el cliente)
  id_agreement        INT          NULL,
  id_paymentmethod    INT          NULL,
  currency            VARCHAR(3)   NOT NULL DEFAULT 'PEN',
  requested_amount    DECIMAL(11,2) NOT NULL DEFAULT 0,
  granted_amount      DECIMAL(11,2) NOT NULL DEFAULT 0,
  interest_rate       DECIMAL(7,3) NOT NULL DEFAULT 0,             -- %
  interest_type       VARCHAR(20)  NULL,                           -- Simple / ...
  installment_count   INT          NOT NULL DEFAULT 0,
  monthly_installment DECIMAL(11,2) NOT NULL DEFAULT 0,
  total_amount        DECIMAL(11,2) NOT NULL DEFAULT 0,            -- monto total a pagar
  tcea                DECIMAL(7,3) NULL,
  grace_period        INT          NOT NULL DEFAULT 0,
  payment_day         INT          NULL,
  deposit_bank        VARCHAR(80)  NULL,
  deposit_account     VARCHAR(40)  NULL,
  observation         VARCHAR(1000) NULL,
  record_status       VARCHAR(30)  NULL,                           -- estado del registro: Pendiente, En curso, Rechazado…
  loan_status         VARCHAR(30)  NULL,                           -- estado del préstamo: Al día, Vencido, Cancelado…
  is_refinanced       TINYINT(1)   NOT NULL DEFAULT 0,
  restructuring_capital DECIMAL(11,2) NULL,
  restructuring_total DECIMAL(11,2) NULL,
  record_date         DATETIME     NULL,
  approval_date       DATETIME     NULL,
  recorder_id         INT          NULL,                           -- employee.id_employee (userLegacyId)
  approver_id         INT          NULL,                           -- employee.id_employee (approvalUserLegacyId)
  responsible_name    VARCHAR(128) NULL,
  approver_name       VARCHAR(128) NULL,
  deleted             TINYINT(1)   NOT NULL DEFAULT 0,
  synced_at           DATETIME     NULL,                           -- última copia desde el sistema de préstamos
  KEY ix_ploan_customer (id_customer),
  KEY ix_ploan_agreement (id_agreement),
  KEY ix_ploan_code (code),
  KEY ix_ploan_doc (doc_number)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS ploan_installment (
  id_ploan_installment INT         NOT NULL PRIMARY KEY,           -- installmentId
  id_ploan            INT          NOT NULL,
  num                 INT          NOT NULL,
  due_date            DATE         NOT NULL,
  capital_amount      DECIMAL(11,2) NOT NULL DEFAULT 0,
  interest_amount     DECIMAL(11,2) NOT NULL DEFAULT 0,
  additional_amount   DECIMAL(11,2) NOT NULL DEFAULT 0,
  total_amount        DECIMAL(11,2) NOT NULL DEFAULT 0,
  amount_to_pay       DECIMAL(11,2) NOT NULL DEFAULT 0,
  paid_amount         DECIMAL(11,2) NOT NULL DEFAULT 0,
  paid_date           DATE         NULL,
  status              VARCHAR(30)  NULL,                           -- Pendiente, Pagado, Aplazado…
  restructured        TINYINT(1)   NOT NULL DEFAULT 0,
  active              TINYINT(1)   NOT NULL DEFAULT 1,
  KEY ix_pli_loan (id_ploan, num),
  KEY ix_pli_due (due_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS ploan_payment (
  id_ploan_payment    INT          NOT NULL PRIMARY KEY,           -- paymentId
  id_ploan            INT          NULL,
  loan_code           VARCHAR(20)  NULL,
  receipt_number      VARCHAR(40)  NULL,
  amount              DECIMAL(11,2) NOT NULL DEFAULT 0,
  id_paymentmethod    INT          NULL,
  installments        VARCHAR(255) NULL,                           -- números de cuota que cubre, p. ej. «3,4»
  status              VARCHAR(30)  NULL,
  note                VARCHAR(1000) NULL,
  record_date         DATETIME     NULL,
  recorder_id         INT          NULL,
  responsible_name    VARCHAR(128) NULL,
  deleted             TINYINT(1)   NOT NULL DEFAULT 0,
  KEY ix_plp_loan (id_ploan),
  KEY ix_plp_date (record_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS ploan_restructuring (
  id_ploan_restructuring INT       NOT NULL PRIMARY KEY,           -- restructuringId
  id_ploan            INT          NULL,
  loan_code           VARCHAR(20)  NULL,
  type                VARCHAR(40)  NULL,                           -- Refinanciación, Reprogramación, Aplazamiento…
  correlative         VARCHAR(20)  NULL,
  restructured_amount DECIMAL(11,2) NOT NULL DEFAULT 0,
  new_amount          DECIMAL(11,2) NOT NULL DEFAULT 0,
  installments        VARCHAR(255) NULL,
  active              TINYINT(1)   NOT NULL DEFAULT 1,
  record_date         DATETIME     NULL,
  recorder_id         INT          NULL,
  approver_id         INT          NULL,
  responsible_name    VARCHAR(128) NULL,
  KEY ix_plr_loan (id_ploan)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Datos de evaluación del socio para préstamos (ingresos, liquidez, condición laboral, límite)
CREATE TABLE IF NOT EXISTS ploan_customer_info (
  id_customer         INT          NOT NULL PRIMARY KEY,
  income              DECIMAL(11,2) NULL,
  net_income          DECIMAL(11,2) NULL,
  credit_limit        DECIMAL(11,2) NULL,
  condition_code      VARCHAR(30)  NULL,
  is_client           TINYINT(1)   NULL,
  updated_at          DATETIME     NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
