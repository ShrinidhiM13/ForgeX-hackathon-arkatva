-- DischargeLoop MySQL / MariaDB 11.8 Schema
-- Designed for Hostinger Remote MySQL & scalable local/serverless execution.
-- Idempotent: safe to run repeatedly without dropping existing tables.

SET NAMES utf8mb4;
SET time_zone = '+00:00';

CREATE TABLE IF NOT EXISTS users (
    id INT AUTO_INCREMENT PRIMARY KEY,
    email VARCHAR(191) NOT NULL UNIQUE,
    password_hash VARCHAR(255) NOT NULL,
    full_name VARCHAR(150) NOT NULL,
    role VARCHAR(32) NOT NULL COMMENT 'admin | doctor | nurse',
    phone VARCHAR(32) NULL,
    department VARCHAR(120) NULL,
    is_active TINYINT(1) NOT NULL DEFAULT 1,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    INDEX idx_users_role_active (role, is_active)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS system_settings (
    setting_key VARCHAR(100) PRIMARY KEY,
    setting_value VARCHAR(255) NOT NULL,
    description VARCHAR(255) NULL,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS patients (
    id INT AUTO_INCREMENT PRIMARY KEY,
    mrn VARCHAR(64) NOT NULL UNIQUE,
    full_name VARCHAR(150) NOT NULL,
    date_of_birth DATE NULL,
    gender VARCHAR(24) NULL,
    phone VARCHAR(32) NOT NULL,
    email VARCHAR(191) NULL,
    address TEXT NULL,
    blood_group VARCHAR(16) NULL,
    primary_diagnosis VARCHAR(255) NULL,
    discharge_date DATE NULL,
    assigned_doctor_id INT NULL,
    assigned_nurse_id INT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'active' COMMENT 'active | completed | escalated',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT fk_patients_doctor FOREIGN KEY (assigned_doctor_id) REFERENCES users(id) ON DELETE SET NULL,
    CONSTRAINT fk_patients_nurse FOREIGN KEY (assigned_nurse_id) REFERENCES users(id) ON DELETE SET NULL,
    INDEX idx_patients_doctor (assigned_doctor_id, status),
    INDEX idx_patients_nurse (assigned_nurse_id, status),
    INDEX idx_patients_phone (phone)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS caregivers (
    id INT AUTO_INCREMENT PRIMARY KEY,
    patient_id INT NOT NULL,
    full_name VARCHAR(150) NOT NULL,
    relationship VARCHAR(64) NULL,
    phone VARCHAR(32) NOT NULL,
    email VARCHAR(191) NULL,
    is_primary TINYINT(1) NOT NULL DEFAULT 1,
    preferred_for_calls TINYINT(1) NOT NULL DEFAULT 0,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT fk_caregivers_patient FOREIGN KEY (patient_id) REFERENCES patients(id) ON DELETE CASCADE,
    INDEX idx_caregivers_patient (patient_id, is_primary)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS discharge_summaries (
    id INT AUTO_INCREMENT PRIMARY KEY,
    patient_id INT NOT NULL,
    author_id INT NULL,
    source_type VARCHAR(24) NOT NULL DEFAULT 'form' COMMENT 'form | pdf',
    original_filename VARCHAR(255) NULL,
    storage_path VARCHAR(500) NULL,
    raw_text LONGTEXT NULL,
    redacted_text LONGTEXT NULL,
    extracted_json JSON NULL,
    model_used VARCHAR(100) NULL,
    approval_status VARCHAR(32) NOT NULL DEFAULT 'pending_review' COMMENT 'pending_review | approved | rejected',
    approved_by INT NULL,
    approved_at DATETIME NULL,
    notes TEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT fk_ds_patient FOREIGN KEY (patient_id) REFERENCES patients(id) ON DELETE CASCADE,
    CONSTRAINT fk_ds_author FOREIGN KEY (author_id) REFERENCES users(id) ON DELETE SET NULL,
    CONSTRAINT fk_ds_approver FOREIGN KEY (approved_by) REFERENCES users(id) ON DELETE SET NULL,
    INDEX idx_ds_patient_status (patient_id, approval_status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS care_plans (
    id INT AUTO_INCREMENT PRIMARY KEY,
    patient_id INT NOT NULL,
    discharge_summary_id INT NOT NULL,
    title VARCHAR(200) NOT NULL,
    summary TEXT NULL,
    medications_json JSON NULL,
    instructions_json JSON NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'draft' COMMENT 'draft | approved | active | completed',
    approved_by INT NULL,
    approved_at DATETIME NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT fk_cp_patient FOREIGN KEY (patient_id) REFERENCES patients(id) ON DELETE CASCADE,
    CONSTRAINT fk_cp_summary FOREIGN KEY (discharge_summary_id) REFERENCES discharge_summaries(id) ON DELETE CASCADE,
    CONSTRAINT fk_cp_approver FOREIGN KEY (approved_by) REFERENCES users(id) ON DELETE SET NULL,
    INDEX idx_cp_patient_status (patient_id, status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS care_plan_tasks (
    id INT AUTO_INCREMENT PRIMARY KEY,
    care_plan_id INT NOT NULL,
    patient_id INT NOT NULL,
    task_type VARCHAR(32) NOT NULL COMMENT 'appointment | lab_test | dressing | medication | follow_up',
    title VARCHAR(200) NOT NULL,
    description TEXT NULL,
    due_at DATETIME NOT NULL,
    reminder_hours_before INT NOT NULL DEFAULT 24,
    requires_call TINYINT(1) NOT NULL DEFAULT 1,
    approval_status VARCHAR(32) NOT NULL DEFAULT 'pending' COMMENT 'pending | approved | rejected',
    status VARCHAR(32) NOT NULL DEFAULT 'upcoming' COMMENT 'upcoming | scheduled | confirmed | completed | missed | cancelled',
    completed_at DATETIME NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT fk_cpt_plan FOREIGN KEY (care_plan_id) REFERENCES care_plans(id) ON DELETE CASCADE,
    CONSTRAINT fk_cpt_patient FOREIGN KEY (patient_id) REFERENCES patients(id) ON DELETE CASCADE,
    INDEX idx_cpt_due (approval_status, status, due_at),
    INDEX idx_cpt_patient (patient_id, status, due_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS appointment_slots (
    id INT AUTO_INCREMENT PRIMARY KEY,
    slot_type VARCHAR(40) NOT NULL COMMENT 'doctor | lab_test | dressing | home_sample_collection',
    provider_id INT NULL,
    provider_name VARCHAR(150) NOT NULL,
    location VARCHAR(200) NOT NULL,
    slot_start DATETIME NOT NULL,
    slot_end DATETIME NOT NULL,
    capacity INT NOT NULL DEFAULT 1,
    booked_count INT NOT NULL DEFAULT 0,
    is_available TINYINT(1) NOT NULL DEFAULT 1,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT fk_slot_provider FOREIGN KEY (provider_id) REFERENCES users(id) ON DELETE SET NULL,
    INDEX idx_slots_avail (slot_type, is_available, slot_start)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS appointments (
    id INT AUTO_INCREMENT PRIMARY KEY,
    patient_id INT NOT NULL,
    care_plan_task_id INT NULL,
    slot_id INT NULL,
    appointment_type VARCHAR(40) NOT NULL COMMENT 'doctor | lab_test | dressing | home_sample_collection',
    doctor_id INT NULL,
    scheduled_start DATETIME NOT NULL,
    scheduled_end DATETIME NOT NULL,
    location VARCHAR(200) NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'pending' COMMENT 'pending | confirmed | rescheduled | cancelled | completed | missed',
    booking_source VARCHAR(24) NOT NULL DEFAULT 'manual' COMMENT 'manual | voice | auto',
    confirmation_code VARCHAR(32) NOT NULL,
    notes TEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT fk_appt_patient FOREIGN KEY (patient_id) REFERENCES patients(id) ON DELETE CASCADE,
    CONSTRAINT fk_appt_task FOREIGN KEY (care_plan_task_id) REFERENCES care_plan_tasks(id) ON DELETE SET NULL,
    CONSTRAINT fk_appt_slot FOREIGN KEY (slot_id) REFERENCES appointment_slots(id) ON DELETE SET NULL,
    CONSTRAINT fk_appt_doctor FOREIGN KEY (doctor_id) REFERENCES users(id) ON DELETE SET NULL,
    INDEX idx_appt_patient_status (patient_id, status, scheduled_start),
    INDEX idx_appt_conf_code (confirmation_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS voice_calls (
    id INT AUTO_INCREMENT PRIMARY KEY,
    patient_id INT NOT NULL,
    caregiver_id INT NULL,
    care_plan_task_id INT NULL,
    appointment_id INT NULL,
    dedupe_key VARCHAR(191) NULL UNIQUE,
    recipient_type VARCHAR(24) NOT NULL DEFAULT 'patient' COMMENT 'patient | caregiver',
    to_number VARCHAR(32) NOT NULL,
    from_number VARCHAR(32) NOT NULL,
    sip_trunk_id VARCHAR(64) NOT NULL,
    call_purpose VARCHAR(48) NOT NULL COMMENT 'appointment_reminder | lab_reminder | dressing_reminder | follow_up',
    language VARCHAR(16) NOT NULL DEFAULT 'en',
    ai_script TEXT NULL,
    scheduled_for DATETIME NOT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'scheduled' COMMENT 'scheduled | queued | in_progress | completed | failed | retry_scheduled | exhausted',
    attempt_count INT NOT NULL DEFAULT 0,
    max_retries INT NOT NULL DEFAULT 3,
    next_retry_at DATETIME NULL,
    room_name VARCHAR(191) NULL,
    sip_call_id VARCHAR(191) NULL,
    outcome VARCHAR(48) NULL COMMENT 'confirmed | rejected | missed | requested_help | requested_reschedule | needs_human_assistance | unknown',
    outcome_summary TEXT NULL,
    transcript LONGTEXT NULL,
    recording_url TEXT NULL,
    completed_at DATETIME NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT fk_vc_patient FOREIGN KEY (patient_id) REFERENCES patients(id) ON DELETE CASCADE,
    CONSTRAINT fk_vc_caregiver FOREIGN KEY (caregiver_id) REFERENCES caregivers(id) ON DELETE SET NULL,
    CONSTRAINT fk_vc_task FOREIGN KEY (care_plan_task_id) REFERENCES care_plan_tasks(id) ON DELETE SET NULL,
    CONSTRAINT fk_vc_appt FOREIGN KEY (appointment_id) REFERENCES appointments(id) ON DELETE SET NULL,
    INDEX idx_vc_schedule (status, scheduled_for),
    INDEX idx_vc_retry (status, next_retry_at),
    INDEX idx_vc_room (room_name),
    INDEX idx_vc_patient (patient_id, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS call_attempts (
    id INT AUTO_INCREMENT PRIMARY KEY,
    voice_call_id INT NOT NULL,
    attempt_number INT NOT NULL,
    room_name VARCHAR(191) NULL,
    sip_call_id VARCHAR(191) NULL,
    dispatch_id VARCHAR(191) NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'initiated' COMMENT 'initiated | answered | unanswered | failed | completed',
    error_message TEXT NULL,
    duration_seconds INT NULL,
    transcript LONGTEXT NULL,
    outcome VARCHAR(48) NULL,
    raw_payload JSON NULL,
    started_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    ended_at DATETIME NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT fk_ca_call FOREIGN KEY (voice_call_id) REFERENCES voice_calls(id) ON DELETE CASCADE,
    INDEX idx_ca_call (voice_call_id, attempt_number),
    INDEX idx_ca_room (room_name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS escalations (
    id INT AUTO_INCREMENT PRIMARY KEY,
    patient_id INT NOT NULL,
    assigned_nurse_id INT NULL,
    voice_call_id INT NULL,
    appointment_id INT NULL,
    care_plan_task_id INT NULL,
    trigger_type VARCHAR(48) NOT NULL COMMENT 'repeated_failed_calls | missed_appointment | patient_help_request | needs_human_assistance | rejected_appointment | manual',
    priority VARCHAR(24) NOT NULL DEFAULT 'high' COMMENT 'low | medium | high | critical',
    ai_summary TEXT NOT NULL,
    pending_action TEXT NOT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'open' COMMENT 'open | in_progress | resolved',
    resolution_notes TEXT NULL,
    resolved_by INT NULL,
    resolved_at DATETIME NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT fk_esc_patient FOREIGN KEY (patient_id) REFERENCES patients(id) ON DELETE CASCADE,
    CONSTRAINT fk_esc_nurse FOREIGN KEY (assigned_nurse_id) REFERENCES users(id) ON DELETE SET NULL,
    CONSTRAINT fk_esc_call FOREIGN KEY (voice_call_id) REFERENCES voice_calls(id) ON DELETE SET NULL,
    CONSTRAINT fk_esc_appt FOREIGN KEY (appointment_id) REFERENCES appointments(id) ON DELETE SET NULL,
    CONSTRAINT fk_esc_task FOREIGN KEY (care_plan_task_id) REFERENCES care_plan_tasks(id) ON DELETE SET NULL,
    CONSTRAINT fk_esc_resolver FOREIGN KEY (resolved_by) REFERENCES users(id) ON DELETE SET NULL,
    INDEX idx_esc_nurse_status (assigned_nurse_id, status, priority),
    INDEX idx_esc_patient (patient_id, status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS patient_timeline_events (
    id INT AUTO_INCREMENT PRIMARY KEY,
    patient_id INT NOT NULL,
    event_type VARCHAR(48) NOT NULL,
    title VARCHAR(200) NOT NULL,
    description TEXT NULL,
    related_entity_type VARCHAR(64) NULL,
    related_entity_id INT NULL,
    actor_user_id INT NULL,
    metadata_json JSON NULL,
    occurred_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT fk_pte_patient FOREIGN KEY (patient_id) REFERENCES patients(id) ON DELETE CASCADE,
    CONSTRAINT fk_pte_actor FOREIGN KEY (actor_user_id) REFERENCES users(id) ON DELETE SET NULL,
    INDEX idx_pte_patient_time (patient_id, occurred_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS tpa_documents (
    id INT AUTO_INCREMENT PRIMARY KEY,
    patient_id INT NOT NULL,
    discharge_summary_id INT NULL,
    document_name VARCHAR(200) NOT NULL,
    document_type VARCHAR(80) NOT NULL,
    tpa_provider VARCHAR(120) NULL,
    claim_reference VARCHAR(100) NULL,
    file_name VARCHAR(255) NULL,
    storage_path VARCHAR(500) NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'pending' COMMENT 'pending | submitted | completed',
    submitted_at DATETIME NULL,
    completed_at DATETIME NULL,
    uploaded_by INT NULL,
    notes TEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT fk_tpa_patient FOREIGN KEY (patient_id) REFERENCES patients(id) ON DELETE CASCADE,
    CONSTRAINT fk_tpa_ds FOREIGN KEY (discharge_summary_id) REFERENCES discharge_summaries(id) ON DELETE SET NULL,
    CONSTRAINT fk_tpa_uploader FOREIGN KEY (uploaded_by) REFERENCES users(id) ON DELETE SET NULL,
    INDEX idx_tpa_patient_status (patient_id, status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
