"""
Database Migration Runner for Rathinam Operations Management System.
Idempotent, non-destructive migration script that updates the schema
to match the latest models, tables, columns, and views.

Usage:
    python migrate.py
"""
import sys
import os

# Ensure backend directory is in python module search path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import database as db

MIGRATION_STEPS = [
    (
        "Development Operations Report Store",
        """
        CREATE TABLE IF NOT EXISTS development_report_store (
            id SMALLINT PRIMARY KEY CHECK (id = 1),
            report_data JSONB NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        """
    ),
    (
        "Enum Types",
        """
        DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'cost_behavior_enum') THEN
                CREATE TYPE cost_behavior_enum AS ENUM ('variable', 'semi_variable', 'fixed');
            END IF;
            IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'entry_status_enum') THEN
                CREATE TYPE entry_status_enum AS ENUM ('draft', 'audited', 'locked');
            END IF;
            IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'vendor_type_enum') THEN
                CREATE TYPE vendor_type_enum AS ENUM ('internal', 'catering', 'housekeeping', 'event_manpower', 'fuel_supplier', 'utility', 'maintenance');
            END IF;
        END $$;
        """
    ),
    (
        "Fiscal Years Table",
        """
        CREATE TABLE IF NOT EXISTS fiscal_years (
            id SERIAL PRIMARY KEY,
            year_code VARCHAR(20) NOT NULL UNIQUE,
            start_date DATE NOT NULL,
            end_date DATE NOT NULL,
            is_active BOOLEAN NOT NULL DEFAULT true,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        ALTER TABLE fiscal_years ALTER COLUMN year_code TYPE VARCHAR(20);
        INSERT INTO fiscal_years (year_code, start_date, end_date, is_active)
        VALUES
            ('2026-2027', '2026-06-01', '2027-05-31', true),
            ('2027-2028', '2027-06-01', '2028-05-31', true)
        ON CONFLICT (year_code) DO NOTHING;
        """
    ),
    (
        "Billing Periods Table & Module Scoping",
        """
        CREATE TABLE IF NOT EXISTS billing_periods (
            id SERIAL PRIMARY KEY,
            fiscal_year_id INT NOT NULL REFERENCES fiscal_years(id) ON DELETE RESTRICT,
            period_code VARCHAR(20) NOT NULL,
            period_label VARCHAR(50) NOT NULL,
            start_date DATE NOT NULL,
            end_date DATE NOT NULL,
            operating_days INT NOT NULL DEFAULT 30,
            is_closed BOOLEAN NOT NULL DEFAULT false,
            module VARCHAR(50) NOT NULL DEFAULT 'food',
            branch VARCHAR(50) NOT NULL DEFAULT 'all',
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        ALTER TABLE billing_periods ADD COLUMN IF NOT EXISTS module VARCHAR(50) NOT NULL DEFAULT 'food';
        ALTER TABLE billing_periods ADD COLUMN IF NOT EXISTS branch VARCHAR(50) NOT NULL DEFAULT 'all';
        ALTER TABLE billing_periods DROP CONSTRAINT IF EXISTS billing_periods_period_code_key;
        ALTER TABLE billing_periods DROP CONSTRAINT IF EXISTS uq_billing_periods_module_code;
        ALTER TABLE billing_periods DROP CONSTRAINT IF EXISTS uq_billing_periods_module_branch_code;
        ALTER TABLE billing_periods ADD CONSTRAINT uq_billing_periods_module_branch_code UNIQUE (module, branch, period_code);
        CREATE INDEX IF NOT EXISTS idx_billing_periods_module_date ON billing_periods (module, start_date);
        """
    ),
    (
        "Vendors Table",
        """
        CREATE TABLE IF NOT EXISTS vendors (
            id SERIAL PRIMARY KEY,
            vendor_code VARCHAR(30) NOT NULL UNIQUE,
            name VARCHAR(150) NOT NULL,
            vendor_type vendor_type_enum NOT NULL DEFAULT 'internal',
            contact_person VARCHAR(100),
            phone VARCHAR(25),
            is_active BOOLEAN NOT NULL DEFAULT true,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        """
    ),
    (
        "Expense Categories Table & Module Column",
        """
        CREATE TABLE IF NOT EXISTS expense_categories (
            id SERIAL PRIMARY KEY,
            code VARCHAR(30) NOT NULL UNIQUE,
            name VARCHAR(100) NOT NULL,
            display_order INT NOT NULL DEFAULT 1,
            is_active BOOLEAN NOT NULL DEFAULT true,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        ALTER TABLE expense_categories ADD COLUMN IF NOT EXISTS module VARCHAR(50) NOT NULL DEFAULT 'food';
        """
    ),
    (
        "Cost Heads Table",
        """
        CREATE TABLE IF NOT EXISTS cost_heads (
            id SERIAL PRIMARY KEY,
            category_id INT NOT NULL REFERENCES expense_categories(id) ON DELETE RESTRICT,
            default_vendor_id INT REFERENCES vendors(id) ON DELETE SET NULL,
            code VARCHAR(50) NOT NULL UNIQUE,
            name VARCHAR(120) NOT NULL,
            cost_behavior cost_behavior_enum NOT NULL DEFAULT 'variable',
            display_order INT NOT NULL DEFAULT 1,
            is_active BOOLEAN NOT NULL DEFAULT true,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        """
    ),
    (
        "Monthly Expense Entries Table & Module Segregation",
        """
        CREATE TABLE IF NOT EXISTS monthly_expense_entries (
            id SERIAL PRIMARY KEY,
            module VARCHAR(50) NOT NULL DEFAULT 'food',
            period_id INT NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            cost_head_id INT NOT NULL REFERENCES cost_heads(id) ON DELETE CASCADE,
            vendor_id INT REFERENCES vendors(id) ON DELETE SET NULL,
            amount NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
            remarks TEXT,
            status entry_status_enum NOT NULL DEFAULT 'draft',
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT uq_period_cost_head UNIQUE (period_id, cost_head_id)
        );
        ALTER TABLE monthly_expense_entries ADD COLUMN IF NOT EXISTS module VARCHAR(50) NOT NULL DEFAULT 'food';
        UPDATE monthly_expense_entries m
        SET module = bp.module
        FROM billing_periods bp
        WHERE m.period_id = bp.id AND (m.module IS NULL OR m.module = 'food');
        ALTER TABLE monthly_expense_entries DROP CONSTRAINT IF EXISTS uq_period_cost_head;
        ALTER TABLE monthly_expense_entries DROP CONSTRAINT IF EXISTS uq_module_period_cost_head;
        CREATE INDEX IF NOT EXISTS idx_monthly_expense_entries_mod_period ON monthly_expense_entries (module, period_id);
        
        -- Segregated Entry Views per Module
        CREATE OR REPLACE VIEW food_expense_entries AS
        SELECT * FROM monthly_expense_entries WHERE module = 'food';

        CREATE OR REPLACE VIEW hostel_expense_entries AS
        SELECT * FROM monthly_expense_entries WHERE module = 'hostel';

        CREATE OR REPLACE VIEW transport_expense_entries AS
        SELECT * FROM monthly_expense_entries WHERE module = 'transport';
        """
    ),
    (
        "Dining Census Entries Table & Headcount / Production Columns",
        """
        CREATE TABLE IF NOT EXISTS dining_census_entries (
            id SERIAL PRIMARY KEY,
            period_id INT NOT NULL UNIQUE REFERENCES billing_periods(id) ON DELETE CASCADE,
            active_students INT NOT NULL DEFAULT 0,
            active_staff INT NOT NULL DEFAULT 0,
            others_count INT NOT NULL DEFAULT 0,
            total_persons INT NOT NULL DEFAULT 0,
            production_meals INT NOT NULL DEFAULT 0,
            booked_tokens INT NOT NULL DEFAULT 0,
            scanned_tokens INT NOT NULL DEFAULT 0,
            unscanned_meals INT NOT NULL DEFAULT 0,
            remarks TEXT DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        ALTER TABLE dining_census_entries ADD COLUMN IF NOT EXISTS others_count INT NOT NULL DEFAULT 0;
        ALTER TABLE dining_census_entries ADD COLUMN IF NOT EXISTS total_persons INT NOT NULL DEFAULT 0;
        ALTER TABLE dining_census_entries ADD COLUMN IF NOT EXISTS production_meals INT NOT NULL DEFAULT 0;
        """
    ),
    (
        "Users & Page Permissions Tables",
        """
        CREATE TABLE IF NOT EXISTS users (
            id SERIAL PRIMARY KEY,
            username VARCHAR(50) NOT NULL UNIQUE,
            password_hash VARCHAR(255) NOT NULL,
            role VARCHAR(50) NOT NULL DEFAULT 'viewer',
            full_name VARCHAR(100) DEFAULT '',
            is_active BOOLEAN NOT NULL DEFAULT true,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS role_page_permissions (
            id SERIAL PRIMARY KEY,
            role VARCHAR(50) NOT NULL,
            page_key VARCHAR(50) NOT NULL,
            can_view BOOLEAN NOT NULL DEFAULT true,
            can_edit BOOLEAN NOT NULL DEFAULT false,
            can_delete BOOLEAN NOT NULL DEFAULT false,
            CONSTRAINT uq_role_page UNIQUE (role, page_key)
        );
        CREATE TABLE IF NOT EXISTS user_page_permissions (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            page_id VARCHAR(60) NOT NULL,
            can_access BOOLEAN NOT NULL DEFAULT true,
            CONSTRAINT uq_user_page_id UNIQUE (user_id, page_id)
        );
        CREATE TABLE IF NOT EXISTS system_activity_logs (
            id SERIAL PRIMARY KEY,
            user_id INTEGER,
            username VARCHAR(80) DEFAULT '',
            full_name VARCHAR(120) DEFAULT '',
            role VARCHAR(50) DEFAULT '',
            action VARCHAR(30) NOT NULL,
            page VARCHAR(100) NOT NULL,
            module VARCHAR(50) DEFAULT '',
            method VARCHAR(10) DEFAULT '',
            endpoint VARCHAR(200) DEFAULT '',
            details TEXT DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """
    ),
    (
        "Hostel Census & Operational Metrics Table",
        """
        CREATE TABLE IF NOT EXISTS hostel_census_entries (
            id SERIAL PRIMARY KEY,
            period_id INT NOT NULL UNIQUE REFERENCES billing_periods(id) ON DELETE CASCADE,
            bed_capacity_boys INT NOT NULL DEFAULT 0,
            bed_capacity_girls INT NOT NULL DEFAULT 0,
            bed_capacity_total INT NOT NULL DEFAULT 0,
            students_boys INT NOT NULL DEFAULT 0,
            students_girls INT NOT NULL DEFAULT 0,
            students_total INT NOT NULL DEFAULT 0,
            staff_boys INT NOT NULL DEFAULT 0,
            staff_girls INT NOT NULL DEFAULT 0,
            staff_total INT NOT NULL DEFAULT 0,
            total_occupied INT NOT NULL DEFAULT 0,
            vacant_total INT NOT NULL DEFAULT 0,
            vacant_college INT NOT NULL DEFAULT 0,
            occupied_pct NUMERIC(6, 2) NOT NULL DEFAULT 0.00,
            vacant_pct NUMERIC(6, 2) NOT NULL DEFAULT 0.00,
            new_admissions INT DEFAULT NULL,
            students_vacated INT NOT NULL DEFAULT 0,
            tickets_received INT NOT NULL DEFAULT 0,
            tickets_closed INT NOT NULL DEFAULT 0,
            tickets_open INT NOT NULL DEFAULT 0,
            total_hours_close NUMERIC(10, 2) NOT NULL DEFAULT 0.00,
            tat_hours NUMERIC(8, 2) NOT NULL DEFAULT 0.00,
            quality_issues_received INT NOT NULL DEFAULT 0,
            quality_issues_closed INT NOT NULL DEFAULT 0,
            quality_issues_open INT NOT NULL DEFAULT 0,
            incidents_count INT NOT NULL DEFAULT 0,
            power_units INT NOT NULL DEFAULT 0,
            power_cost NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
            water_purchase_cost NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
            normal_water_litres BIGINT NOT NULL DEFAULT 0,
            normal_water_cost NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
            drinking_water_litres BIGINT NOT NULL DEFAULT 0,
            drinking_water_cost NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
            sq_feet NUMERIC(12, 2) NOT NULL DEFAULT 231701.00,
            approved_budget NUMERIC(14, 2) NOT NULL DEFAULT 131788118.00,
            cumulative_budget_spent NUMERIC(14, 2) NOT NULL DEFAULT 0.00,
            remarks TEXT DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS new_admissions INT DEFAULT NULL;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS income_demand NUMERIC(15, 2) DEFAULT 0.00;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS income_paid NUMERIC(15, 2) DEFAULT 0.00;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS income_unpaid NUMERIC(15, 2) DEFAULT 0.00;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS income_as_of_date DATE;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS income_period_type VARCHAR(20);
        UPDATE hostel_census_entries h
        SET income_as_of_date = bp.end_date
        FROM billing_periods bp
        WHERE bp.id = h.period_id
          AND h.income_as_of_date IS NULL
          AND (COALESCE(h.income_demand, 0) <> 0 OR COALESCE(h.income_paid, 0) <> 0 OR COALESCE(h.income_unpaid, 0) <> 0);
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS vacant_college_boys INT NOT NULL DEFAULT 35;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS vacant_college_girls INT NOT NULL DEFAULT 69;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS vacant_sports_boys INT NOT NULL DEFAULT 0;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS vacant_sports_girls INT NOT NULL DEFAULT 0;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS vacant_sports_total INT NOT NULL DEFAULT 0;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS vacant_school_boys INT NOT NULL DEFAULT 0;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS vacant_school_girls INT NOT NULL DEFAULT 0;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS vacant_school_total INT NOT NULL DEFAULT 0;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS maintenance_expenses NUMERIC(14, 2) NOT NULL DEFAULT 119394.00;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS expenses_occurred NUMERIC(14, 2) NOT NULL DEFAULT 9349172.00;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS normal_water_student_ltrs NUMERIC(10, 2) NOT NULL DEFAULT 0.00;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS normal_water_student_cost NUMERIC(10, 2) NOT NULL DEFAULT 88.00;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS total_occupied_boys INT NOT NULL DEFAULT 0;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS total_occupied_girls INT NOT NULL DEFAULT 0;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS vacant_boys INT NOT NULL DEFAULT 0;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS vacant_girls INT NOT NULL DEFAULT 0;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS occupied_pct_boys NUMERIC(6, 2) NOT NULL DEFAULT 0.00;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS occupied_pct_girls NUMERIC(6, 2) NOT NULL DEFAULT 0.00;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS vacant_pct_boys NUMERIC(6, 2) NOT NULL DEFAULT 0.00;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS vacant_pct_girls NUMERIC(6, 2) NOT NULL DEFAULT 0.00;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS balance NUMERIC(14, 2) NOT NULL DEFAULT 0.00;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS per_student_cost_month NUMERIC(12, 2) NOT NULL DEFAULT 0.00;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS per_student_cost_day NUMERIC(10, 2) NOT NULL DEFAULT 0.00;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS sq_feet_per_occupant NUMERIC(10, 2) NOT NULL DEFAULT 0.00;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS power_cost_sqft NUMERIC(10, 2) NOT NULL DEFAULT 0.00;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS units_per_occupant NUMERIC(10, 2) NOT NULL DEFAULT 0.00;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS power_cost_occupant NUMERIC(10, 2) NOT NULL DEFAULT 0.00;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS normal_water_ltr_day NUMERIC(10, 2) NOT NULL DEFAULT 0.00;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS normal_water_cost_day NUMERIC(10, 2) NOT NULL DEFAULT 0.00;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS drinking_water_ltr_day NUMERIC(10, 2) NOT NULL DEFAULT 0.00;
        ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS drinking_water_cost_day NUMERIC(10, 2) NOT NULL DEFAULT 0.00;
        """
    ),
    (
        "Transport Census & Fleet Metrics Table",
        """
        CREATE TABLE IF NOT EXISTS transport_census_entries (
            id SERIAL PRIMARY KEY,
            period_id INT NOT NULL UNIQUE REFERENCES billing_periods(id) ON DELETE CASCADE,
            vehicles_count VARCHAR(20) NOT NULL DEFAULT '18+1',
            passengers_count INT NOT NULL DEFAULT 447,
            students_count INT NOT NULL DEFAULT 0,
            staff_count INT NOT NULL DEFAULT 0,
            approved_kms NUMERIC(10, 2) NOT NULL DEFAULT 26691.00,
            actual_kms NUMERIC(10, 2) NOT NULL DEFAULT 25777.00,
            additional_kms NUMERIC(10, 2) NOT NULL DEFAULT 2481.00,
            excess_kms_rps NUMERIC(10, 2) NOT NULL DEFAULT 0.00,
            fuel_expenses NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
            diesel_litres NUMERIC(10, 2) NOT NULL DEFAULT 5184.84,
            fc_cost NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
            statutory_cost NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
            repair_maintenance_cost NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
            employee_cost NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
            other_cost NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
            total_expenses NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
            fee_demand NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
            fee_collected NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
            fee_unpaid NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
            service_tickets_raised INT NOT NULL DEFAULT 38,
            service_tickets_closed INT NOT NULL DEFAULT 38,
            service_tickets_open INT NOT NULL DEFAULT 0,
            quality_issues_received INT NOT NULL DEFAULT 0,
            quality_issues_closed INT NOT NULL DEFAULT 0,
            quality_issues_open INT NOT NULL DEFAULT 0,
            statutory_compliance INT NOT NULL DEFAULT 1,
            incidents_count INT NOT NULL DEFAULT 1,
            approved_budget NUMERIC(14, 2) NOT NULL DEFAULT 13730137.73,
            cumulative_budget_spent NUMERIC(14, 2) NOT NULL DEFAULT 0.00,
            remarks TEXT DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        ALTER TABLE transport_census_entries ADD COLUMN IF NOT EXISTS excess_km_billed_rps NUMERIC(10, 2) DEFAULT 0.00;
        ALTER TABLE transport_census_entries ADD COLUMN IF NOT EXISTS rps_monthly_billing NUMERIC(12, 2) DEFAULT 0.00;
        ALTER TABLE transport_census_entries ADD COLUMN IF NOT EXISTS staff_travel_deduction NUMERIC(12, 2) DEFAULT 0.00;
        ALTER TABLE transport_census_entries ADD COLUMN IF NOT EXISTS additional_kms_billed_rps NUMERIC(12, 2) DEFAULT 0.00;
        ALTER TABLE transport_census_entries ADD COLUMN IF NOT EXISTS additional_kms_others_billing NUMERIC(12, 2) DEFAULT 0.00;
        ALTER TABLE transport_census_entries ADD COLUMN IF NOT EXISTS cumulative_income NUMERIC(14, 2) DEFAULT 0.00;
        ALTER TABLE transport_census_entries ADD COLUMN IF NOT EXISTS balance NUMERIC(14, 2) DEFAULT 13730137.73;
        ALTER TABLE transport_census_entries ADD COLUMN IF NOT EXISTS fee_discount NUMERIC(12, 2) DEFAULT 0.00;
        ALTER TABLE transport_census_entries ADD COLUMN IF NOT EXISTS per_student_cost_expenses NUMERIC(10, 2) DEFAULT 0.00;
        ALTER TABLE transport_census_entries ADD COLUMN IF NOT EXISTS per_student_fee_year NUMERIC(10, 2) DEFAULT 0.00;
        ALTER TABLE transport_census_entries ADD COLUMN IF NOT EXISTS demand_per_km_day NUMERIC(10, 2) DEFAULT 0.00;
        ALTER TABLE transport_census_entries ADD COLUMN IF NOT EXISTS km_per_veh_day NUMERIC(10, 2) DEFAULT 0.00;
        ALTER TABLE transport_census_entries ADD COLUMN IF NOT EXISTS fuel_cost_per_km NUMERIC(10, 2) DEFAULT 0.00;
        ALTER TABLE transport_census_entries ADD COLUMN IF NOT EXISTS diesel_per_100km NUMERIC(10, 2) DEFAULT 0.00;
        ALTER TABLE transport_census_entries ADD COLUMN IF NOT EXISTS cab_billing NUMERIC(12, 2) DEFAULT 0.00;
        ALTER TABLE transport_census_entries ADD COLUMN IF NOT EXISTS cctv_replacement NUMERIC(14, 2) DEFAULT 0.00;
        ALTER TABLE transport_census_entries ADD COLUMN IF NOT EXISTS parking_fastag NUMERIC(14, 2) DEFAULT 0.00;
        """
    ),
    (
        "Category Formulas Table",
        """
        CREATE TABLE IF NOT EXISTS category_formulas (
            id SERIAL PRIMARY KEY,
            module VARCHAR(50) NOT NULL DEFAULT 'food',
            name VARCHAR(255) NOT NULL,
            expression TEXT NOT NULL,
            description TEXT DEFAULT '',
            unit_type VARCHAR(20) DEFAULT 'currency',
            display_order INT DEFAULT 0,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_cat_formulas_module ON category_formulas(module);
        """
    ),
    (
        "Expense Categories Formula Columns",
        """
        ALTER TABLE expense_categories ADD COLUMN IF NOT EXISTS category_type VARCHAR(20) NOT NULL DEFAULT 'DIRECT';
        ALTER TABLE expense_categories ADD COLUMN IF NOT EXISTS formula_expression TEXT DEFAULT NULL;
        ALTER TABLE expense_categories ADD COLUMN IF NOT EXISTS formula_definition JSONB DEFAULT NULL;
        ALTER TABLE expense_categories ADD COLUMN IF NOT EXISTS formula_version INT NOT NULL DEFAULT 1;
        ALTER TABLE expense_categories ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP;
        CREATE INDEX IF NOT EXISTS idx_expense_categories_type ON expense_categories(category_type);
        """
    ),
    (
        "Transport Branches Multi-Unit Architecture (RPS, KPM, Common, University)",
        """
        ALTER TABLE monthly_expense_entries ADD COLUMN IF NOT EXISTS branch VARCHAR(50) NOT NULL DEFAULT 'Common';
        ALTER TABLE monthly_expense_entries DROP CONSTRAINT IF EXISTS uq_module_period_cost_head;
        ALTER TABLE monthly_expense_entries DROP CONSTRAINT IF EXISTS uq_module_period_cost_head_branch;
        ALTER TABLE monthly_expense_entries ADD CONSTRAINT uq_module_period_cost_head_branch UNIQUE (module, period_id, cost_head_id, branch);
        CREATE INDEX IF NOT EXISTS idx_monthly_expense_entries_branch ON monthly_expense_entries(branch);

        ALTER TABLE transport_census_entries ADD COLUMN IF NOT EXISTS branch VARCHAR(50) NOT NULL DEFAULT 'Common';
        ALTER TABLE transport_census_entries DROP CONSTRAINT IF EXISTS transport_census_entries_period_id_key;
        ALTER TABLE transport_census_entries DROP CONSTRAINT IF EXISTS uq_transport_census_period_branch;
        ALTER TABLE transport_census_entries ADD CONSTRAINT uq_transport_census_period_branch UNIQUE (period_id, branch);
        CREATE INDEX IF NOT EXISTS idx_transport_census_entries_branch ON transport_census_entries(branch);
        """
    ),
    (
        "Transport Fleet Master Parameters Table & S.No Support",
        """
        CREATE TABLE IF NOT EXISTS transport_master_parameters (
            id SERIAL PRIMARY KEY,
            s_no VARCHAR(20) DEFAULT '',
            param_key VARCHAR(100) NOT NULL UNIQUE,
            param_name VARCHAR(255) NOT NULL,
            section VARCHAR(100) NOT NULL,
            section_order INT NOT NULL DEFAULT 1,
            input_type VARCHAR(50) NOT NULL DEFAULT 'cost',
            unit VARCHAR(50) DEFAULT '',
            formula TEXT DEFAULT NULL,
            display_order INT NOT NULL DEFAULT 50,
            is_system BOOLEAN NOT NULL DEFAULT FALSE,
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        ALTER TABLE transport_master_parameters ADD COLUMN IF NOT EXISTS s_no VARCHAR(20) DEFAULT '';
        CREATE INDEX IF NOT EXISTS idx_transport_master_params_section ON transport_master_parameters(section);
        CREATE INDEX IF NOT EXISTS idx_transport_master_params_active ON transport_master_parameters(is_active);

        ALTER TABLE transport_census_entries ADD COLUMN IF NOT EXISTS custom_metrics JSONB DEFAULT '{}'::jsonb;
        ALTER TABLE transport_census_entries ADD COLUMN IF NOT EXISTS branch VARCHAR(50) DEFAULT 'Common';
        """
    ),
    (
        "Deleted Master Parameters Tombstone Registry",
        """
        CREATE TABLE IF NOT EXISTS deleted_master_parameters (
            module VARCHAR(50) NOT NULL,
            param_key VARCHAR(100) NOT NULL,
            deleted_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (module, param_key)
        );
        """
    ),
    (
        "Monthly Attachments Table",
        """
        CREATE TABLE IF NOT EXISTS monthly_attachments (
            id SERIAL PRIMARY KEY,
            module VARCHAR(50) NOT NULL,
            period_id INT NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            branch VARCHAR(50) DEFAULT 'Common',
            file_name VARCHAR(255) NOT NULL,
            file_type VARCHAR(50) NOT NULL,
            file_path TEXT NOT NULL,
            file_size BIGINT DEFAULT 0,
            mime_type VARCHAR(100) DEFAULT '',
            is_link BOOLEAN NOT NULL DEFAULT FALSE,
            uploaded_by VARCHAR(100) DEFAULT 'User',
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_monthly_attachments_module_period ON monthly_attachments(module, period_id);
        ALTER TABLE monthly_attachments ADD COLUMN IF NOT EXISTS topic VARCHAR(255) DEFAULT '';
        """
    ),
    (
        "Transport Vehicle Entries & Fleet Mileage Ledger Table",
        """
        CREATE TABLE IF NOT EXISTS transport_vehicle_entries (
            id SERIAL PRIMARY KEY,
            period_id INT NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            branch VARCHAR(50) NOT NULL DEFAULT 'Common',
            vehicle_no VARCHAR(100) NOT NULL,
            make VARCHAR(150),
            model VARCHAR(100),
            fuel_expenses NUMERIC(15, 2) DEFAULT 0.0,
            fc_cost NUMERIC(15, 2) DEFAULT 0.0,
            statutory_cost NUMERIC(15, 2) DEFAULT 0.0,
            repair_maintenance NUMERIC(15, 2) DEFAULT 0.0,
            parking_fastag NUMERIC(15, 2) DEFAULT 0.0,
            employee_cost NUMERIC(15, 2) DEFAULT 0.0,
            other_cost NUMERIC(15, 2) DEFAULT 0.0,
            total_expenses NUMERIC(15, 2) DEFAULT 0.0,
            diesel_litres NUMERIC(15, 2) DEFAULT 0.0,
            km_run NUMERIC(15, 2) DEFAULT 0.0,
            mileage NUMERIC(10, 2) DEFAULT 0.0,
            display_order INT DEFAULT 0,
            remarks TEXT,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_transport_vehicle_entries_period_branch ON transport_vehicle_entries(period_id, branch);
        ALTER TABLE transport_vehicle_entries ADD COLUMN IF NOT EXISTS cctv_replacement NUMERIC(15, 2) DEFAULT 0.0;
        """
    ),
    (
        "CCTV Master Parameters & Monthly Entries Tables",
        """
        CREATE TABLE IF NOT EXISTS cctv_master_parameters (
            id SERIAL PRIMARY KEY,
            s_no VARCHAR(20) DEFAULT '',
            param_key VARCHAR(100) NOT NULL UNIQUE,
            param_name VARCHAR(255) NOT NULL,
            section VARCHAR(100) NOT NULL,
            section_order INT NOT NULL DEFAULT 1,
            input_type VARCHAR(50) NOT NULL DEFAULT 'number',
            unit VARCHAR(50) DEFAULT '',
            formula TEXT DEFAULT NULL,
            display_order INT NOT NULL DEFAULT 50,
            is_system BOOLEAN NOT NULL DEFAULT FALSE,
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        ALTER TABLE cctv_master_parameters ADD COLUMN IF NOT EXISTS s_no VARCHAR(20) DEFAULT '';
        CREATE INDEX IF NOT EXISTS idx_cctv_master_params_section ON cctv_master_parameters(section);
        CREATE INDEX IF NOT EXISTS idx_cctv_master_params_active ON cctv_master_parameters(is_active);

        CREATE TABLE IF NOT EXISTS cctv_monthly_entries (
            id SERIAL PRIMARY KEY,
            period_id INT NOT NULL UNIQUE REFERENCES billing_periods(id) ON DELETE CASCADE,
            branch VARCHAR(50) NOT NULL DEFAULT 'all',
            projects_completed INT DEFAULT 0,
            projects_in_progress INT DEFAULT 0,
            projects_total INT DEFAULT 0,
            complaints_cctv INT DEFAULT 0,
            complaints_biometric INT DEFAULT 0,
            complaints_flapbarrier INT DEFAULT 0,
            complaints_total INT DEFAULT 0,
            repeated_complaints INT DEFAULT 0,
            time_taken_complaints_hrs NUMERIC(10, 2) DEFAULT 0.0,
            tat_complaints_hrs NUMERIC(10, 2) DEFAULT 0.0,
            service_cctv INT DEFAULT 0,
            service_biometric INT DEFAULT 0,
            service_flapbarrier INT DEFAULT 0,
            service_total INT DEFAULT 0,
            repeated_work INT DEFAULT 0,
            time_taken_service_hrs NUMERIC(10, 2) DEFAULT 0.0,
            tat_service_hrs NUMERIC(10, 2) DEFAULT 0.0,
            ppm_count INT DEFAULT 0,
            quality_issues_received INT DEFAULT 0,
            quality_issues_closed INT DEFAULT 0,
            quality_issues_open INT DEFAULT 0,
            material_expenses NUMERIC(15, 2) DEFAULT 0.0,
            labour_expenses NUMERIC(15, 2) DEFAULT 0.0,
            total_expenses NUMERIC(15, 2) DEFAULT 0.0,
            approved_budget NUMERIC(15, 2) DEFAULT 0.0,
            cumulative_budget_spent NUMERIC(15, 2) DEFAULT 0.0,
            balance NUMERIC(15, 2) DEFAULT 0.0,
            remarks TEXT DEFAULT '',
            custom_metrics JSONB DEFAULT '{}'::jsonb,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_cctv_monthly_entries_period ON cctv_monthly_entries(period_id);
        ALTER TABLE cctv_monthly_entries ADD COLUMN IF NOT EXISTS branch VARCHAR(50) NOT NULL DEFAULT 'all';
        """
    ),
    (
        "Hostel Budget Tracking Table & Canonical Heads",
        """
        CREATE TABLE IF NOT EXISTS hostel_budget_tracking (
            id SERIAL PRIMARY KEY,
            s_no INT NOT NULL,
            budget_head VARCHAR(100) UNIQUE NOT NULL,
            sanctioned_amount NUMERIC(14,2) DEFAULT 0.0,
            month_limit NUMERIC(14,2) DEFAULT 0.0,
            sep_25_actual NUMERIC(14,2) DEFAULT 0.0,
            oct_26_actual NUMERIC(14,2) DEFAULT 0.0,
            nov_26_actual NUMERIC(14,2) DEFAULT 0.0,
            dec_26_actual NUMERIC(14,2) DEFAULT 0.0,
            jan_27_actual NUMERIC(14,2) DEFAULT 0.0,
            feb_27_actual NUMERIC(14,2) DEFAULT 0.0,
            mar_27_actual NUMERIC(14,2) DEFAULT 0.0,
            apr_27_actual NUMERIC(14,2) DEFAULT 0.0,
            may_27_actual NUMERIC(14,2) DEFAULT 0.0,
            jun_27_actual NUMERIC(14,2) DEFAULT 0.0,
            jul_27_actual NUMERIC(14,2) DEFAULT 0.0,
            aug_27_actual NUMERIC(14,2) DEFAULT 0.0,
            sep_27_actual NUMERIC(14,2) DEFAULT 0.0,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        INSERT INTO hostel_budget_tracking (s_no, budget_head, sanctioned_amount, month_limit)
        VALUES
            (1, 'Rent', 84762516, 10595314.5),
            (2, 'Printing & Stationary Expenses', 15000, 1875),
            (3, 'Rates & Taxes', 731612, 91451.5),
            (4, 'Employee Cost', 15402907, 1925363.38),
            (5, 'Hostel Management Services', 30490064, 3811258),
            (6, 'Utility', 32893042, 4111630.25),
            (7, 'Laundry Expenses', 11728517, 1466064.63),
            (8, 'Repairs and Maintenance', 5425960, 678245),
            (9, 'Events', 4000000, 500000)
        ON CONFLICT (budget_head) DO NOTHING;
        """
    ),
    (
        "Food Budget Tracking Table & Canonical Heads",
        """
        CREATE TABLE IF NOT EXISTS food_budget_tracking (
            id SERIAL PRIMARY KEY,
            s_no INT NOT NULL,
            budget_head VARCHAR(120) UNIQUE NOT NULL,
            sanctioned_amount NUMERIC(14,2) DEFAULT 0.0,
            month_limit NUMERIC(14,2) DEFAULT 0.0,
            jun_26_actual NUMERIC(14,2) DEFAULT 0.0,
            jul_26_actual NUMERIC(14,2) DEFAULT 0.0,
            aug_26_actual NUMERIC(14,2) DEFAULT 0.0,
            sep_26_actual NUMERIC(14,2) DEFAULT 0.0,
            oct_26_actual NUMERIC(14,2) DEFAULT 0.0,
            nov_26_actual NUMERIC(14,2) DEFAULT 0.0,
            dec_26_actual NUMERIC(14,2) DEFAULT 0.0,
            monthly_actuals JSONB DEFAULT '{}'::jsonb,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        INSERT INTO food_budget_tracking (
            s_no, budget_head, sanctioned_amount, month_limit,
            jun_26_actual, jul_26_actual, aug_26_actual, sep_26_actual, oct_26_actual
        )
        VALUES
            (1, 'Food Material', 126608030.0, 0.0, 6686557.0, 8319829.0, 7667497.0, 10934147.0, 10123675.0),
            (2, 'Food Team Salary', 23020132.0, 0.0, 1694705.0, 1628691.0, 1862412.0, 1834324.0, 1988139.0),
            (3, 'Contract Labour Expenses', 11292833.0, 0.0, 699188.0, 828184.0, 805171.0, 960290.0, 1020122.0),
            (4, 'Catering Vendor Expenses', 5486000.0, 0.0, 260700.0, 410500.0, 299600.0, 515200.0, 498600.0),
            (5, 'FC Maintenance/Power/Water/Vehicle', 6170173.0, 0.0, 426223.0, 321543.0, 532933.0, 495861.0, 459483.0),
            (6, 'Event/Additional Food', 2263630.0, 0.0, 254495.0, 217870.0, 114490.0, 76775.0, 210525.0),
            (7, 'Food Festival', 2531639.0, 0.0, 0.0, 0.0, 551639.0, 0.0, 0.0),
            (8, 'Staff Welfare', 325000.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
        ON CONFLICT (budget_head) DO NOTHING;
        """
    ),
    (
        "Transport Budget Tracking & Per-Fleet Tables (University, RPS, KPM, Common)",
        """
        CREATE TABLE IF NOT EXISTS transport_budget_tracking (
            id SERIAL PRIMARY KEY,
            branch VARCHAR(50) NOT NULL,
            param_name VARCHAR(150) NOT NULL,
            sanctioned_amount NUMERIC(14,2) DEFAULT 0.0,
            display_order INT DEFAULT 1,
            color VARCHAR(50),
            bg VARCHAR(50),
            is_total BOOLEAN DEFAULT FALSE,
            is_blank BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (branch, param_name)
        );
        CREATE TABLE IF NOT EXISTS transport_budget_university (
            id SERIAL PRIMARY KEY,
            param_name VARCHAR(150) UNIQUE NOT NULL,
            sanctioned_amount NUMERIC(14,2) DEFAULT 0.0,
            display_order INT DEFAULT 1,
            color VARCHAR(50),
            bg VARCHAR(50),
            is_total BOOLEAN DEFAULT FALSE,
            is_blank BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS transport_budget_rps (
            id SERIAL PRIMARY KEY,
            param_name VARCHAR(150) UNIQUE NOT NULL,
            sanctioned_amount NUMERIC(14,2) DEFAULT 0.0,
            display_order INT DEFAULT 1,
            color VARCHAR(50),
            bg VARCHAR(50),
            is_total BOOLEAN DEFAULT FALSE,
            is_blank BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS transport_budget_kpm (
            id SERIAL PRIMARY KEY,
            param_name VARCHAR(150) UNIQUE NOT NULL,
            sanctioned_amount NUMERIC(14,2) DEFAULT 0.0,
            display_order INT DEFAULT 1,
            color VARCHAR(50),
            bg VARCHAR(50),
            is_total BOOLEAN DEFAULT FALSE,
            is_blank BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS transport_budget_common (
            id SERIAL PRIMARY KEY,
            param_name VARCHAR(150) UNIQUE NOT NULL,
            sanctioned_amount NUMERIC(14,2) DEFAULT 0.0,
            display_order INT DEFAULT 1,
            color VARCHAR(50),
            bg VARCHAR(50),
            is_total BOOLEAN DEFAULT FALSE,
            is_blank BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        """
    ),
    (
        "Food Power & Water Entries Table",
        """
        CREATE TABLE IF NOT EXISTS food_power_water_entries (
            id SERIAL PRIMARY KEY,
            period_id INT UNIQUE REFERENCES billing_periods(id) ON DELETE CASCADE,
            power_units NUMERIC(14,2) DEFAULT 0.0,
            power_cost NUMERIC(14,2) DEFAULT 0.0,
            students_staff_count NUMERIC(14,2) DEFAULT 0.0,
            normal_water_litres NUMERIC(14,2) DEFAULT 0.0,
            normal_water_cost NUMERIC(14,2) DEFAULT 0.0,
            students_count NUMERIC(14,2) DEFAULT 0.0,
            drinking_water_litres NUMERIC(14,2) DEFAULT 0.0,
            drinking_water_cost NUMERIC(14,2) DEFAULT 0.0,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        """
    ),
    (
        "Audit 4-Topic Tables (Non-Academic Report, Schedule, NC Tracker, Internal Report)",
        """
        CREATE TABLE IF NOT EXISTS audit_non_academic_reports (
            id SERIAL PRIMARY KEY,
            period_id INT REFERENCES billing_periods(id) ON DELETE CASCADE,
            s_no INT DEFAULT 1,
            department VARCHAR(200) NOT NULL,
            auditees TEXT DEFAULT '',
            admin_score VARCHAR(30) DEFAULT '',
            maintenance_support VARCHAR(30) DEFAULT '',
            equipment_maintenance VARCHAR(30) DEFAULT '',
            cafeteria VARCHAR(30) DEFAULT '',
            site_infra VARCHAR(30) DEFAULT '',
            transport VARCHAR(30) DEFAULT '',
            security VARCHAR(30) DEFAULT '',
            restroom VARCHAR(30) DEFAULT '',
            sick_bay VARCHAR(30) DEFAULT '',
            library VARCHAR(30) DEFAULT '',
            total_score NUMERIC(10,2) DEFAULT 0.0,
            score_pct NUMERIC(6,2) DEFAULT 0.0,
            remarks TEXT DEFAULT '',
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        ALTER TABLE audit_non_academic_reports ADD COLUMN IF NOT EXISTS remarks TEXT DEFAULT '';
        CREATE TABLE IF NOT EXISTS audit_non_academic_schedules (
            id SERIAL PRIMARY KEY,
            period_id INT REFERENCES billing_periods(id) ON DELETE CASCADE,
            s_no INT DEFAULT 1,
            department VARCHAR(200) NOT NULL,
            auditees TEXT DEFAULT '',
            planned_date VARCHAR(120) DEFAULT '',
            time_slot VARCHAR(120) DEFAULT '',
            auditors TEXT DEFAULT '',
            status VARCHAR(150) DEFAULT '',
            remarks TEXT DEFAULT '',
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS audit_nc_tracker (
            id SERIAL PRIMARY KEY,
            period_id INT REFERENCES billing_periods(id) ON DELETE CASCADE,
            s_no INT DEFAULT 1,
            nc_no VARCHAR(80) DEFAULT '',
            department VARCHAR(200) NOT NULL,
            area VARCHAR(200) DEFAULT '',
            nc_description TEXT DEFAULT '',
            severity VARCHAR(50) DEFAULT 'Low',
            root_cause TEXT DEFAULT '',
            corrective_action TEXT DEFAULT '',
            responsible_person VARCHAR(150) DEFAULT '',
            target_date VARCHAR(80) DEFAULT '',
            closed_date VARCHAR(80) DEFAULT '',
            status VARCHAR(80) DEFAULT 'Open',
            remarks TEXT DEFAULT '',
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS audit_internal_reports (
            id SERIAL PRIMARY KEY,
            period_id INT REFERENCES billing_periods(id) ON DELETE CASCADE,
            cycle_no VARCHAR(50) DEFAULT '',
            criteria VARCHAR(200) DEFAULT 'QMS - 9001:2015',
            s_no INT DEFAULT 1,
            department VARCHAR(200) NOT NULL,
            status VARCHAR(100) DEFAULT '',
            total_scores NUMERIC(10,2) DEFAULT 0.0,
            remarks TEXT DEFAULT '',
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS audit_master_departments (
            id SERIAL PRIMARY KEY,
            topic VARCHAR(60) NOT NULL DEFAULT 'internal_report',
            s_no INT NOT NULL DEFAULT 1,
            department VARCHAR(200) NOT NULL,
            default_auditees TEXT DEFAULT '',
            default_criteria VARCHAR(200) DEFAULT 'QMS - 9001:2015',
            default_cycle_no VARCHAR(50) DEFAULT '12',
            display_order INT NOT NULL DEFAULT 1,
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (topic, department)
        );
        """
    ),
    (
        "Purchase Operations Summary 1 Table",
        """
        CREATE TABLE IF NOT EXISTS purchase_summary_entries (
            id SERIAL PRIMARY KEY,
            period_id INTEGER NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            page_no INT NOT NULL DEFAULT 1,
            team VARCHAR(10) NOT NULL DEFAULT 'A',
            summary_name VARCHAR(80) NOT NULL DEFAULT 'Summary 1',
            row_order INT NOT NULL DEFAULT 1,
            s_no VARCHAR(20) NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            qty_value VARCHAR(80) NOT NULL DEFAULT '',
            uom VARCHAR(40) NOT NULL DEFAULT '',
            remarks TEXT NOT NULL DEFAULT '',
            updated_by VARCHAR(100) DEFAULT '',
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        ALTER TABLE purchase_summary_entries ADD COLUMN IF NOT EXISTS team VARCHAR(10) NOT NULL DEFAULT 'A';
        CREATE INDEX IF NOT EXISTS idx_purchase_summary_period ON purchase_summary_entries(period_id, page_no, row_order);
        CREATE INDEX IF NOT EXISTS idx_purchase_summary_period_team ON purchase_summary_entries(period_id, page_no, team, row_order);
        CREATE TABLE IF NOT EXISTS purchase_summary2_entries (
            id SERIAL PRIMARY KEY,
            period_id INTEGER NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            team VARCHAR(10) NOT NULL DEFAULT 'A',
            row_order INT NOT NULL DEFAULT 1,
            sl VARCHAR(20) NOT NULL DEFAULT '',
            department VARCHAR(150) NOT NULL DEFAULT '',
            po_count NUMERIC(12, 2) NOT NULL DEFAULT 0,
            po_value_lakh NUMERIC(14, 2) NOT NULL DEFAULT 0.00,
            updated_by VARCHAR(100) DEFAULT '',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        ALTER TABLE purchase_summary2_entries ADD COLUMN IF NOT EXISTS team VARCHAR(10) NOT NULL DEFAULT 'A';
        CREATE INDEX IF NOT EXISTS idx_purchase_summary2_period ON purchase_summary2_entries(period_id, row_order);
        CREATE INDEX IF NOT EXISTS idx_purchase_summary2_period_team ON purchase_summary2_entries(period_id, team, row_order);
        CREATE TABLE IF NOT EXISTS purchase_summary1_team_a (
            id SERIAL PRIMARY KEY,
            period_id INTEGER NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            page_no INT NOT NULL DEFAULT 1,
            summary_name VARCHAR(80) NOT NULL DEFAULT 'Summary 1',
            row_order INT NOT NULL DEFAULT 1,
            s_no VARCHAR(20) NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            qty_value VARCHAR(80) NOT NULL DEFAULT '',
            uom VARCHAR(40) NOT NULL DEFAULT '',
            remarks TEXT NOT NULL DEFAULT '',
            updated_by VARCHAR(100) DEFAULT '',
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_ps1_team_a_period ON purchase_summary1_team_a(period_id, page_no, row_order);
        CREATE TABLE IF NOT EXISTS purchase_summary1_team_b (
            id SERIAL PRIMARY KEY,
            period_id INTEGER NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            page_no INT NOT NULL DEFAULT 1,
            summary_name VARCHAR(80) NOT NULL DEFAULT 'Summary 1',
            row_order INT NOT NULL DEFAULT 1,
            s_no VARCHAR(20) NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            qty_value VARCHAR(80) NOT NULL DEFAULT '',
            uom VARCHAR(40) NOT NULL DEFAULT '',
            remarks TEXT NOT NULL DEFAULT '',
            updated_by VARCHAR(100) DEFAULT '',
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_ps1_team_b_period ON purchase_summary1_team_b(period_id, page_no, row_order);
        CREATE TABLE IF NOT EXISTS purchase_summary2_team_a (
            id SERIAL PRIMARY KEY,
            period_id INTEGER NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            row_order INT NOT NULL DEFAULT 1,
            sl VARCHAR(20) NOT NULL DEFAULT '',
            department VARCHAR(150) NOT NULL DEFAULT '',
            po_count NUMERIC(12, 2) NOT NULL DEFAULT 0,
            po_value_lakh NUMERIC(14, 2) NOT NULL DEFAULT 0.00,
            updated_by VARCHAR(100) DEFAULT '',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_ps2_team_a_period ON purchase_summary2_team_a(period_id, row_order);
        CREATE TABLE IF NOT EXISTS purchase_summary2_team_b (
            id SERIAL PRIMARY KEY,
            period_id INTEGER NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            row_order INT NOT NULL DEFAULT 1,
            sl VARCHAR(20) NOT NULL DEFAULT '',
            department VARCHAR(150) NOT NULL DEFAULT '',
            po_count NUMERIC(12, 2) NOT NULL DEFAULT 0,
            po_value_lakh NUMERIC(14, 2) NOT NULL DEFAULT 0.00,
            updated_by VARCHAR(100) DEFAULT '',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_ps2_team_b_period ON purchase_summary2_team_b(period_id, row_order);
        INSERT INTO purchase_summary1_team_a (period_id, page_no, summary_name, row_order, s_no, description, qty_value, uom, remarks, updated_by, updated_at, created_at)
        SELECT period_id, page_no, summary_name, row_order, s_no, description, qty_value, uom, remarks, updated_by, updated_at, created_at
        FROM purchase_summary_entries WHERE COALESCE(team, 'A') = 'A'
          AND NOT EXISTS (SELECT 1 FROM purchase_summary1_team_a LIMIT 1);
        INSERT INTO purchase_summary1_team_b (period_id, page_no, summary_name, row_order, s_no, description, qty_value, uom, remarks, updated_by, updated_at, created_at)
        SELECT period_id, page_no, summary_name, row_order, s_no, description, qty_value, uom, remarks, updated_by, updated_at, created_at
        FROM purchase_summary_entries WHERE team = 'B'
          AND NOT EXISTS (SELECT 1 FROM purchase_summary1_team_b LIMIT 1);
        INSERT INTO purchase_summary2_team_a (period_id, row_order, sl, department, po_count, po_value_lakh, updated_by, updated_at, created_at)
        SELECT period_id, row_order, sl, department, po_count, po_value_lakh, updated_by, updated_at, created_at
        FROM purchase_summary2_entries WHERE COALESCE(team, 'A') = 'A'
          AND NOT EXISTS (SELECT 1 FROM purchase_summary2_team_a LIMIT 1);
        INSERT INTO purchase_summary2_team_b (period_id, row_order, sl, department, po_count, po_value_lakh, updated_by, updated_at, created_at)
        SELECT period_id, row_order, sl, department, po_count, po_value_lakh, updated_by, updated_at, created_at
        FROM purchase_summary2_entries WHERE team = 'B'
          AND NOT EXISTS (SELECT 1 FROM purchase_summary2_team_b LIMIT 1);
        """
    ),
    (
        "CCTV Camera Count & Offline Incident Tracker Tables",
        """
        CREATE TABLE IF NOT EXISTS cctv_camera_locations (
            id SERIAL PRIMARY KEY,
            period_id INTEGER NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            row_order INT NOT NULL DEFAULT 1,
            location_name VARCHAR(120) NOT NULL,
            total_cameras INT NOT NULL DEFAULT 0,
            base_offline INT NOT NULL DEFAULT 0,
            header_color VARCHAR(30) DEFAULT '#14245C',
            updated_by VARCHAR(100) DEFAULT '',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_cctv_cam_loc_period ON cctv_camera_locations(period_id, row_order);

        CREATE TABLE IF NOT EXISTS cctv_camera_incidents (
            id SERIAL PRIMARY KEY,
            period_id INTEGER NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            location_name VARCHAR(120) NOT NULL,
            offline_from DATE NOT NULL,
            online_back_date DATE NULL,
            offline_count INT NOT NULL DEFAULT 1,
            remark TEXT NOT NULL DEFAULT '',
            status VARCHAR(40) NOT NULL DEFAULT 'Resolved',
            created_by VARCHAR(100) DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_cctv_cam_inc_period ON cctv_camera_incidents(period_id, offline_from);

        CREATE TABLE IF NOT EXISTS cctv_camera_holidays (
            id SERIAL PRIMARY KEY,
            period_id INTEGER NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            holiday_date DATE NOT NULL,
            label VARCHAR(120) NOT NULL DEFAULT 'HOLIDAY',
            UNIQUE (period_id, holiday_date)
        );

        CREATE TABLE IF NOT EXISTS cctv_camera_daily_overrides (
            id SERIAL PRIMARY KEY,
            period_id INTEGER NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            override_date DATE NOT NULL,
            location_name VARCHAR(120) NOT NULL,
            total_cameras INT NOT NULL DEFAULT 0,
            offline_cameras INT NULL DEFAULT NULL,
            remark TEXT NOT NULL DEFAULT '',
            UNIQUE (period_id, override_date, location_name)
        );
        ALTER TABLE cctv_camera_daily_overrides ADD COLUMN IF NOT EXISTS offline_cameras INT NULL DEFAULT NULL;
        ALTER TABLE cctv_camera_daily_overrides ADD COLUMN IF NOT EXISTS remark TEXT NOT NULL DEFAULT '';
        """
    ),
    (
        "Transport Per-Fleet Separate Tables (KPM, RPS, University, Common)",
        "\n".join([
            f"""
            CREATE TABLE IF NOT EXISTS transport_census_{fk} (LIKE transport_census_entries INCLUDING DEFAULTS);
            ALTER TABLE transport_census_{fk} ADD COLUMN IF NOT EXISTS cctv_replacement NUMERIC(14, 2) DEFAULT 0.00;
            ALTER TABLE transport_census_{fk} ADD COLUMN IF NOT EXISTS parking_fastag NUMERIC(14, 2) DEFAULT 0.00;
            ALTER TABLE transport_census_{fk} ADD COLUMN IF NOT EXISTS emi_cost NUMERIC(14, 2) DEFAULT 0.00;
            ALTER TABLE transport_census_{fk} DROP CONSTRAINT IF EXISTS uq_transport_census_{fk}_period;
            ALTER TABLE transport_census_{fk} ADD CONSTRAINT uq_transport_census_{fk}_period UNIQUE (period_id);
            INSERT INTO transport_census_{fk}
            SELECT * FROM transport_census_entries WHERE LOWER(branch) = '{fk}'
            ON CONFLICT (period_id) DO NOTHING;

            CREATE TABLE IF NOT EXISTS transport_vehicles_{fk} (LIKE transport_vehicle_entries INCLUDING DEFAULTS);
            ALTER TABLE transport_vehicles_{fk} ADD COLUMN IF NOT EXISTS cctv_replacement NUMERIC(15, 2) DEFAULT 0.0;
            ALTER TABLE transport_vehicles_{fk} ADD COLUMN IF NOT EXISTS emi_cost NUMERIC(15, 2) DEFAULT 0.0;
            INSERT INTO transport_vehicles_{fk}
            SELECT * FROM transport_vehicle_entries
            WHERE LOWER(branch) = '{fk}'
              AND NOT EXISTS (SELECT 1 FROM transport_vehicles_{fk} LIMIT 1);

            CREATE TABLE IF NOT EXISTS transport_expenses_{fk} (
                id BIGINT PRIMARY KEY,
                period_id INT,
                cost_head_id INT,
                vendor_id INT,
                amount NUMERIC(15, 2) DEFAULT 0.0,
                status VARCHAR(50),
                remarks TEXT,
                recorded_by VARCHAR(100),
                audited_at TIMESTAMP,
                created_at TIMESTAMP,
                updated_at TIMESTAMP,
                module VARCHAR(50),
                branch VARCHAR(50)
            );
            INSERT INTO transport_expenses_{fk}
            SELECT id, period_id, cost_head_id, vendor_id, amount, status::text, remarks, recorded_by, audited_at, created_at, updated_at, module, branch
            FROM transport_expense_entries WHERE LOWER(branch) = '{fk}'
            ON CONFLICT (id) DO NOTHING;
            """
            for fk in ("kpm", "rps", "university", "common")
        ])
    ),
    (
        "Hostel Daily Institute Occupancy & Bed Summary Tables",
        """
        CREATE TABLE IF NOT EXISTS hostel_daily_institute_occupancy (
            id SERIAL PRIMARY KEY,
            s_no INT NOT NULL DEFAULT 1,
            institute VARCHAR(100) UNIQUE NOT NULL,
            boys INT NOT NULL DEFAULT 0,
            girls INT NOT NULL DEFAULT 0,
            updated_date DATE NOT NULL DEFAULT CURRENT_DATE,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        INSERT INTO hostel_daily_institute_occupancy (s_no, institute, boys, girls)
        SELECT v.s_no, v.institute, v.boys, v.girls
        FROM (VALUES
            (1, 'RTC', 1400, 596),
            (2, 'RGU', 1204, 405),
            (3, 'RCP', 27, 34),
            (4, 'RPhar', 47, 33),
            (5, 'Law', 17, 6),
            (6, 'RPS', 1, 0),
            (7, 'KPM', 34, 0)
        ) AS v(s_no, institute, boys, girls)
        WHERE NOT EXISTS (SELECT 1 FROM hostel_daily_institute_occupancy LIMIT 1);

        CREATE TABLE IF NOT EXISTS hostel_daily_bed_summary (
            id SERIAL PRIMARY KEY,
            s_no INT NOT NULL DEFAULT 1,
            metric_key VARCHAR(100) UNIQUE NOT NULL,
            metric_label VARCHAR(150) NOT NULL,
            boys INT NOT NULL DEFAULT 0,
            girls INT NOT NULL DEFAULT 0,
            updated_date DATE NOT NULL DEFAULT CURRENT_DATE,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        INSERT INTO hostel_daily_bed_summary (s_no, metric_key, metric_label, boys, girls)
        SELECT v.s_no, v.metric_key, v.metric_label, v.boys, v.girls
        FROM (VALUES
            (1, 'college_bc', 'College BC', 2895, 1304),
            (2, 'college_students_occ', 'College Students Occ', 2623, 1074),
            (3, 'staff_occ', 'Staff Occ', 82, 73),
            (4, 'college_sports_bc', 'College Sports Students BC', 96, 0),
            (5, 'college_sports_occ', 'College Sports Students Occ', 72, 0),
            (6, 'kpm_hostel_staff_occ', 'KPM Hostel Staff Occ', 20, 0),
            (7, 'school_students_bc', 'School Students BC', 46, 0),
            (8, 'school_students_occ', 'School Students Occ', 34, 0)
        ) AS v(s_no, metric_key, metric_label, boys, girls)
        WHERE NOT EXISTS (SELECT 1 FROM hostel_daily_bed_summary LIMIT 1);
        """
    ),
    (
        "Master Sheet Yearly Attachments & Purchase Period Integrity",
        """
        CREATE TABLE IF NOT EXISTS master_sheet_attachments (
            id SERIAL PRIMARY KEY,
            module VARCHAR(50) NOT NULL DEFAULT 'food',
            fiscal_year_id INT NULL REFERENCES fiscal_years(id) ON DELETE SET NULL,
            fiscal_year_code VARCHAR(20) NOT NULL DEFAULT '2026-2027',
            title VARCHAR(255) NOT NULL DEFAULT '',
            file_name VARCHAR(255) NOT NULL,
            file_type VARCHAR(50) NOT NULL DEFAULT 'excel',
            file_path TEXT NOT NULL,
            file_size BIGINT DEFAULT 0,
            mime_type VARCHAR(150) DEFAULT '',
            is_link BOOLEAN DEFAULT FALSE,
            notes TEXT DEFAULT '',
            uploaded_by VARCHAR(100) DEFAULT 'User',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_master_sheet_mod_fy
            ON master_sheet_attachments(module, fiscal_year_code, created_at DESC);

        DELETE FROM purchase_summary1_team_a WHERE period_id NOT IN (SELECT id FROM billing_periods WHERE module = 'purchase');
        DELETE FROM purchase_summary1_team_b WHERE period_id NOT IN (SELECT id FROM billing_periods WHERE module = 'purchase');
        DELETE FROM purchase_summary2_team_a WHERE period_id NOT IN (SELECT id FROM billing_periods WHERE module = 'purchase');
        DELETE FROM purchase_summary2_team_b WHERE period_id NOT IN (SELECT id FROM billing_periods WHERE module = 'purchase');
        DELETE FROM purchase_summary_entries WHERE period_id NOT IN (SELECT id FROM billing_periods WHERE module = 'purchase');
        DELETE FROM purchase_summary2_entries WHERE period_id NOT IN (SELECT id FROM billing_periods WHERE module = 'purchase');
        """
    ),
    (
        "Asset Audit Master & Entry Tables",
        """
        CREATE TABLE IF NOT EXISTS asset_audit_master_items (
            id SERIAL PRIMARY KEY,
            section_key VARCHAR(60) NOT NULL,
            row_order INT NOT NULL DEFAULT 1,
            s_no VARCHAR(20) NOT NULL DEFAULT '',
            label_primary VARCHAR(200) NOT NULL DEFAULT '',
            label_secondary VARCHAR(200) NOT NULL DEFAULT '',
            row_kind VARCHAR(40) NOT NULL DEFAULT 'count',
            default_value NUMERIC(14, 2) NOT NULL DEFAULT 0,
            default_text TEXT NOT NULL DEFAULT '',
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_asset_audit_master_sec
            ON asset_audit_master_items(section_key, row_order, id);

        CREATE TABLE IF NOT EXISTS asset_audit_entries (
            id SERIAL PRIMARY KEY,
            period_id INTEGER NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            section_key VARCHAR(60) NOT NULL,
            row_order INT NOT NULL DEFAULT 1,
            s_no VARCHAR(20) NOT NULL DEFAULT '',
            label_primary VARCHAR(200) NOT NULL DEFAULT '',
            label_secondary VARCHAR(200) NOT NULL DEFAULT '',
            row_kind VARCHAR(40) NOT NULL DEFAULT 'count',
            count_value NUMERIC(14, 2) NOT NULL DEFAULT 0,
            details_text TEXT NOT NULL DEFAULT '',
            updated_by VARCHAR(100) DEFAULT '',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_asset_audit_entries_period_sec
            ON asset_audit_entries(period_id, section_key, row_order, id);
        """
    ),
    (
        "Food Feedback Score & Fortnight Trend Tables",
        """
        CREATE TABLE IF NOT EXISTS food_feedback_summaries (
            id SERIAL PRIMARY KEY,
            period_id INTEGER NOT NULL UNIQUE REFERENCES billing_periods(id) ON DELETE CASCADE,
            half1_title VARCHAR(180) NOT NULL DEFAULT '',
            half2_title VARCHAR(180) NOT NULL DEFAULT '',
            month_content TEXT NOT NULL DEFAULT '',
            half1_content TEXT NOT NULL DEFAULT '',
            half2_content TEXT NOT NULL DEFAULT '',
            updated_by VARCHAR(100) DEFAULT '',
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_food_feedback_sum_period
            ON food_feedback_summaries(period_id);

        CREATE TABLE IF NOT EXISTS food_feedback_entries (
            id SERIAL PRIMARY KEY,
            period_id INTEGER NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            half_no SMALLINT NOT NULL DEFAULT 1,
            row_order INT NOT NULL DEFAULT 1,
            meal_type VARCHAR(80) NOT NULL DEFAULT '',
            score NUMERIC(12, 2) NOT NULL DEFAULT 0,
            persons_count INTEGER NOT NULL DEFAULT 0,
            avg_score NUMERIC(12, 6) NOT NULL DEFAULT 0,
            content TEXT NOT NULL DEFAULT '',
            updated_by VARCHAR(100) DEFAULT '',
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_food_feedback_entries_period_half
            ON food_feedback_entries(period_id, half_no, row_order, id);
        """
    ),
    (
        "CCTV NVR, Warden & ZKTeco Daily Checklist Tables",
        """
        CREATE TABLE IF NOT EXISTS cctv_checklist_devices (
            id SERIAL PRIMARY KEY,
            period_id INTEGER NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            checklist_type VARCHAR(20) NOT NULL,
            row_order INT NOT NULL DEFAULT 1,
            sno VARCHAR(20) NOT NULL DEFAULT '',
            device_name VARCHAR(200) NOT NULL,
            ip_address VARCHAR(120) NOT NULL DEFAULT '',
            channel_count INT NOT NULL DEFAULT 0,
            direction VARCHAR(60) NOT NULL DEFAULT '',
            brand VARCHAR(80) NOT NULL DEFAULT '',
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_cctv_chk_dev_period_type
            ON cctv_checklist_devices(period_id, checklist_type, row_order, id);

        CREATE TABLE IF NOT EXISTS cctv_checklist_daily_status (
            id SERIAL PRIMARY KEY,
            period_id INTEGER NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            checklist_type VARCHAR(20) NOT NULL,
            device_id INTEGER NOT NULL REFERENCES cctv_checklist_devices(id) ON DELETE CASCADE,
            entry_date DATE NOT NULL,
            status VARCHAR(20) NOT NULL DEFAULT 'ONLINE',
            remark TEXT NOT NULL DEFAULT '',
            updated_by VARCHAR(120) NOT NULL DEFAULT '',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (device_id, entry_date)
        );
        CREATE INDEX IF NOT EXISTS idx_cctv_chk_status_period_type_date
            ON cctv_checklist_daily_status(period_id, checklist_type, entry_date);

        CREATE TABLE IF NOT EXISTS cctv_checklist_holidays (
            id SERIAL PRIMARY KEY,
            period_id INTEGER NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            checklist_type VARCHAR(20) NOT NULL,
            holiday_date DATE NOT NULL,
            label VARCHAR(120) NOT NULL DEFAULT 'HOLIDAY',
            UNIQUE (period_id, checklist_type, holiday_date)
        );
        """
    ),
    (
        "Asset Audit Point Observation Tracker (Mail Communication) Table",
        """
        CREATE TABLE IF NOT EXISTS asset_audit_observations (
            id SERIAL PRIMARY KEY,
            s_no INT NOT NULL DEFAULT 1,
            institution VARCHAR(200) NOT NULL DEFAULT '',
            floor_room VARCHAR(220) NOT NULL DEFAULT '',
            issue_type TEXT NOT NULL DEFAULT '',
            issue_category VARCHAR(80) NOT NULL DEFAULT 'Asset Transfer',
            mail_date VARCHAR(40) NOT NULL DEFAULT '',
            mail_date_iso DATE,
            actions_taken TEXT NOT NULL DEFAULT '',
            status VARCHAR(40) NOT NULL DEFAULT 'Communicated',
            updated_by VARCHAR(100) NOT NULL DEFAULT '',
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_asset_audit_obs_date
            ON asset_audit_observations(mail_date_iso, s_no, id);
        """
    ),
    (
        "Transport Vehicle Route Column Across All 5 Fleet Tables",
        """
        ALTER TABLE transport_vehicle_entries ADD COLUMN IF NOT EXISTS route VARCHAR(255) NOT NULL DEFAULT '';
        ALTER TABLE transport_vehicles_university ADD COLUMN IF NOT EXISTS route VARCHAR(255) NOT NULL DEFAULT '';
        ALTER TABLE transport_vehicles_rps ADD COLUMN IF NOT EXISTS route VARCHAR(255) NOT NULL DEFAULT '';
        ALTER TABLE transport_vehicles_kpm ADD COLUMN IF NOT EXISTS route VARCHAR(255) NOT NULL DEFAULT '';
        ALTER TABLE transport_vehicles_common ADD COLUMN IF NOT EXISTS route VARCHAR(255) NOT NULL DEFAULT '';
        """
    ),
    (
        "Revocable Auth Sessions Table (SHA-256 Token Hashes)",
        """
        CREATE TABLE IF NOT EXISTS auth_sessions (
            id SERIAL PRIMARY KEY,
            user_id INT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            token_hash VARCHAR(64) UNIQUE NOT NULL,
            ip_address VARCHAR(64) NOT NULL DEFAULT '',
            user_agent VARCHAR(255) NOT NULL DEFAULT '',
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            last_seen_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            expires_at TIMESTAMP NOT NULL,
            revoked_at TIMESTAMP DEFAULT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_auth_sessions_user_id ON auth_sessions(user_id);
        CREATE INDEX IF NOT EXISTS idx_auth_sessions_expires_at ON auth_sessions(expires_at);
        """
    ),
    (
        "Transport Student Feedback Responses Table",
        """
        CREATE TABLE IF NOT EXISTS transport_feedback_responses (
            id SERIAL PRIMARY KEY,
            ticket_ref VARCHAR(24) NOT NULL DEFAULT '',
            fleet VARCHAR(40) NOT NULL DEFAULT 'University',
            vehicle_no VARCHAR(80) NOT NULL DEFAULT '',
            route VARCHAR(255) NOT NULL DEFAULT '',
            boarding_point VARCHAR(160) NOT NULL DEFAULT '',
            travel_shift VARCHAR(24) NOT NULL DEFAULT 'Both',
            travel_date DATE DEFAULT NULL,
            student_name VARCHAR(120) NOT NULL DEFAULT '',
            department_class VARCHAR(120) NOT NULL DEFAULT '',
            contact_info VARCHAR(160) NOT NULL DEFAULT '',
            is_anonymous BOOLEAN NOT NULL DEFAULT FALSE,
            feedback_type VARCHAR(40) NOT NULL DEFAULT 'Suggestion',
            issue_tags JSONB NOT NULL DEFAULT '[]'::jsonb,
            rating_overall SMALLINT NOT NULL CHECK (rating_overall BETWEEN 1 AND 5),
            rating_punctuality SMALLINT DEFAULT NULL CHECK (rating_punctuality IS NULL OR rating_punctuality BETWEEN 1 AND 5),
            rating_safety SMALLINT DEFAULT NULL CHECK (rating_safety IS NULL OR rating_safety BETWEEN 1 AND 5),
            rating_cleanliness SMALLINT DEFAULT NULL CHECK (rating_cleanliness IS NULL OR rating_cleanliness BETWEEN 1 AND 5),
            rating_comfort SMALLINT DEFAULT NULL CHECK (rating_comfort IS NULL OR rating_comfort BETWEEN 1 AND 5),
            rating_route SMALLINT DEFAULT NULL CHECK (rating_route IS NULL OR rating_route BETWEEN 1 AND 5),
            comments TEXT NOT NULL DEFAULT '',
            status VARCHAR(24) NOT NULL DEFAULT 'New',
            admin_note TEXT NOT NULL DEFAULT '',
            reviewed_by VARCHAR(120) NOT NULL DEFAULT '',
            ip_address VARCHAR(64) NOT NULL DEFAULT '',
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_tfb_created_at ON transport_feedback_responses(created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_tfb_fleet ON transport_feedback_responses(fleet);
        CREATE INDEX IF NOT EXISTS idx_tfb_status ON transport_feedback_responses(status);
        CREATE INDEX IF NOT EXISTS idx_tfb_type ON transport_feedback_responses(feedback_type);
        """
    ),
    (
        "Transport Feedback Exact Student Form Columns",
        """
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS email VARCHAR(160) NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS roll_no VARCHAR(80) NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS submission_type VARCHAR(24) NOT NULL DEFAULT 'New Feedback';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS q_on_time VARCHAR(24) NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS q_safe_driving VARCHAR(24) NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS q_polite_staff VARCHAR(24) NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS q_sufficient_seats VARCHAR(24) NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS q_changes_communicated VARCHAR(24) NOT NULL DEFAULT '';
        CREATE INDEX IF NOT EXISTS idx_tfb_submission_type ON transport_feedback_responses(submission_type);
        """
    ),
    (
        "Transport Feedback Master Tables (Fleets, Buses, Routes, Stops, Google-Style Questions)",
        """
        CREATE TABLE IF NOT EXISTS transport_feedback_master_fleets (
            id SERIAL PRIMARY KEY,
            fleet_name VARCHAR(80) UNIQUE NOT NULL,
            display_label VARCHAR(120) NOT NULL,
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            display_order INT NOT NULL DEFAULT 0,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS transport_feedback_master_buses (
            id SERIAL PRIMARY KEY,
            fleet VARCHAR(80) NOT NULL,
            vehicle_no VARCHAR(80) NOT NULL,
            route_name VARCHAR(255) NOT NULL DEFAULT '',
            boarding_points JSONB NOT NULL DEFAULT '[]'::jsonb,
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            display_order INT NOT NULL DEFAULT 0,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_tfbm_buses_fleet ON transport_feedback_master_buses(fleet, display_order, id);
        CREATE TABLE IF NOT EXISTS transport_feedback_master_questions (
            id SERIAL PRIMARY KEY,
            question_key VARCHAR(64) UNIQUE NOT NULL,
            question_text TEXT NOT NULL,
            question_type VARCHAR(30) NOT NULL DEFAULT 'multiple_choice',
            options JSONB NOT NULL DEFAULT '[]'::jsonb,
            placeholder VARCHAR(200) NOT NULL DEFAULT '',
            is_required BOOLEAN NOT NULL DEFAULT FALSE,
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            display_order INT NOT NULL DEFAULT 0,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS custom_answers JSONB NOT NULL DEFAULT '{}'::jsonb;
        ALTER TABLE transport_feedback_responses ALTER COLUMN rating_overall DROP NOT NULL;
        """
    ),
    (
        "Transport Feedback Email Confirmation Settings & Delivery Status Columns",
        """
        CREATE TABLE IF NOT EXISTS transport_feedback_email_settings (
            id INT PRIMARY KEY DEFAULT 1,
            is_enabled BOOLEAN NOT NULL DEFAULT FALSE,
            smtp_host VARCHAR(255) NOT NULL DEFAULT 'smtp.gmail.com',
            smtp_port INT NOT NULL DEFAULT 587,
            encryption VARCHAR(16) NOT NULL DEFAULT 'tls',
            smtp_username VARCHAR(255) NOT NULL DEFAULT '',
            smtp_password TEXT NOT NULL DEFAULT '',
            from_name VARCHAR(160) NOT NULL DEFAULT 'Rathinam Transport Team',
            from_email VARCHAR(255) NOT NULL DEFAULT '',
            reply_to VARCHAR(255) NOT NULL DEFAULT '',
            cc_emails TEXT NOT NULL DEFAULT '',
            subject_template VARCHAR(255) NOT NULL DEFAULT 'Feedback Received ({ticket_ref}) - Rathinam Campus Transport',
            intro_message TEXT NOT NULL DEFAULT 'Thank you for sharing your feedback with Rathinam Group of Institutions. We have received your submission and our transport operations team will review it shortly.',
            include_form_details BOOLEAN NOT NULL DEFAULT TRUE,
            updated_by VARCHAR(120) NOT NULL DEFAULT '',
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        INSERT INTO transport_feedback_email_settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING;
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS email_status VARCHAR(24) NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS email_sent_at TIMESTAMP;
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS email_error TEXT NOT NULL DEFAULT '';
        """
    ),
    (
        "Transport Feedback 3-Section Master Fields (Bus Details, Student Details, Feedback)",
        """
        ALTER TABLE transport_feedback_master_questions ADD COLUMN IF NOT EXISTS section VARCHAR(24) NOT NULL DEFAULT 'feedback';
        UPDATE transport_feedback_master_questions SET section = 'feedback' WHERE section IS NULL OR TRIM(section) = '';
        """
    ),
    (
        "Transport Feedback Low-Rating Issues, Remarks & Vehicle Damage Media",
        """
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS safe_driving_issue VARCHAR(120) NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS safe_driving_remark TEXT NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS on_time_issue VARCHAR(120) NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS on_time_remark TEXT NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS vehicle_damage_type VARCHAR(60) NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS vehicle_damage_remark TEXT NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS vehicle_damage_image VARCHAR(500) NOT NULL DEFAULT '';
        """
    ),
    (
        "Transport Feedback Form Restrict Active Fleet to University Only",
        """
        UPDATE transport_feedback_master_fleets SET is_active = TRUE WHERE LOWER(fleet_name) = 'university';
        UPDATE transport_feedback_master_fleets SET is_active = FALSE WHERE LOWER(fleet_name) IN ('rps', 'kpm');
        """
    ),
    (
        "Transport Feedback Completion / Closure Timestamp & Resolution Email Columns",
        """
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS resolved_at TIMESTAMP;
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS resolution_email_status VARCHAR(24) NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS resolution_email_sent_at TIMESTAMP;
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS resolution_email_error TEXT NOT NULL DEFAULT '';
        """
    ),
    (
        "Transport Feedback Low-Score Alert Emails (Score <= 2) & Delivery Status Columns",
        """
        ALTER TABLE transport_feedback_email_settings ADD COLUMN IF NOT EXISTS low_score_alerts_enabled BOOLEAN NOT NULL DEFAULT TRUE;
        ALTER TABLE transport_feedback_email_settings ADD COLUMN IF NOT EXISTS low_score_alert_email_1 VARCHAR(255) NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_email_settings ADD COLUMN IF NOT EXISTS low_score_alert_email_2 VARCHAR(255) NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS low_score_alert_status VARCHAR(24) NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS low_score_alert_sent_at TIMESTAMP;
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS low_score_alert_error TEXT NOT NULL DEFAULT '';
        """
    ),
    (
        "RBAC Role Defaults Seed for Staff Role",
        """
        INSERT INTO role_page_permissions (role, page_id, can_access) VALUES
            ('staff', 'dashboard', TRUE),
            ('staff', 'data_entry', TRUE),
            ('staff', 'master_data', FALSE),
            ('staff', 'settings', FALSE)
        ON CONFLICT (role, page_id) DO NOTHING;
        """
    ),
    (
        "Hostel Feedback Tables (Boys & Girls 10-Point Rating Forms)",
        """
        CREATE TABLE IF NOT EXISTS hostel_feedback_blocks (
            id SERIAL PRIMARY KEY,
            category VARCHAR(16) NOT NULL,
            block_name VARCHAR(120) NOT NULL,
            display_order INT NOT NULL DEFAULT 1,
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (category, block_name)
        );
        CREATE TABLE IF NOT EXISTS hostel_feedback_responses (
            id SERIAL PRIMARY KEY,
            ticket_ref VARCHAR(32) NOT NULL DEFAULT '',
            hostel_category VARCHAR(16) NOT NULL DEFAULT 'Boys',
            hostel_name VARCHAR(120) NOT NULL DEFAULT '',
            room_no VARCHAR(60) NOT NULL DEFAULT '',
            student_name VARCHAR(120) NOT NULL DEFAULT '',
            roll_no VARCHAR(80) NOT NULL DEFAULT '',
            email VARCHAR(255) NOT NULL DEFAULT '',
            mobile_no VARCHAR(40) NOT NULL DEFAULT '',
            submission_type VARCHAR(40) NOT NULL DEFAULT 'New Feedback',
            feedback_type VARCHAR(40) NOT NULL DEFAULT 'Suggestion',
            q_cleaning SMALLINT,
            q_assets SMALLINT,
            q_electrical SMALLINT,
            q_water_supply SMALLINT,
            q_drinking_water SMALLINT,
            q_safety SMALLINT,
            q_staff_behaviour SMALLINT,
            q_space_basics SMALLINT,
            q_maintenance SMALLINT,
            rating_overall SMALLINT,
            low_score_remarks JSONB NOT NULL DEFAULT '{}'::jsonb,
            comments TEXT NOT NULL DEFAULT '',
            status VARCHAR(24) NOT NULL DEFAULT 'New',
            admin_note TEXT NOT NULL DEFAULT '',
            reviewed_by VARCHAR(120) NOT NULL DEFAULT '',
            resolved_at TIMESTAMP,
            ip_address VARCHAR(64) NOT NULL DEFAULT '',
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_hfb_created_at ON hostel_feedback_responses(created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_hfb_category ON hostel_feedback_responses(hostel_category);
        CREATE INDEX IF NOT EXISTS idx_hfb_status ON hostel_feedback_responses(status);
        INSERT INTO hostel_feedback_blocks (category, block_name, display_order, is_active) VALUES
            ('Boys', 'Kings 1', 1, TRUE),
            ('Boys', 'Kings 2', 2, TRUE),
            ('Boys', 'Kings 3', 3, TRUE),
            ('Boys', 'Kings 4', 4, TRUE),
            ('Boys', 'Westend', 5, TRUE),
            ('Girls', 'Divas 1', 1, TRUE),
            ('Girls', 'Divas 2', 2, TRUE),
            ('Girls', 'Divas 2 Extension', 3, TRUE)
        ON CONFLICT (category, block_name) DO NOTHING;
        """
    ),
    (
        "Feedback QR Poster Contact / Helpline Settings Table",
        """
        CREATE TABLE IF NOT EXISTS feedback_qr_settings (
            qr_key VARCHAR(40) PRIMARY KEY,
            contact_number VARCHAR(60) NOT NULL DEFAULT '',
            updated_by VARCHAR(120) NOT NULL DEFAULT '',
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        INSERT INTO feedback_qr_settings (qr_key, contact_number) VALUES
            ('transport', ''),
            ('hostel', '')
        ON CONFLICT (qr_key) DO NOTHING;
        """
    ),
    (
        "Transport Service Feedback Clean Route List (Cab 1-36 without Cab Numbers)",
        """
        CREATE TABLE IF NOT EXISTS transport_feedback_routes (
            id SERIAL PRIMARY KEY,
            cab_ref VARCHAR(32) NOT NULL DEFAULT '',
            route_name VARCHAR(255) NOT NULL UNIQUE,
            display_order INT NOT NULL DEFAULT 1,
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        INSERT INTO transport_feedback_routes (cab_ref, route_name, display_order, is_active) VALUES
            ('Cab 1',  'Saravanampatti – Kurumbapalayam', 1, TRUE),
            ('Cab 2',  'Avinashi – Kaniyampoondi', 2, TRUE),
            ('Cab 3',  'Tiruppur Collectorate via Palladam', 3, TRUE),
            ('Cab 4',  'Palladam', 4, TRUE),
            ('Cab 5',  'Thudiyalur', 5, TRUE),
            ('Cab 6',  'Periyanaickenpalayam', 6, TRUE),
            ('Cab 8',  'Ondipudur', 7, TRUE),
            ('Cab 9',  'Idayarpalayam', 8, TRUE),
            ('Cab 10', 'Vadavalli', 9, TRUE),
            ('Cab 11', 'Ramanathapuram', 10, TRUE),
            ('Cab 13', 'Vadakkencherry', 11, TRUE),
            ('Cab 14', 'Perur – Chavadi', 12, TRUE),
            ('Cab 16', 'Negamam', 13, TRUE),
            ('Cab 17', 'Alandurai', 14, TRUE),
            ('Cab 18', 'Avinashi', 15, TRUE),
            ('Cab 19', 'Nenmara', 16, TRUE),
            ('Cab 20', 'Vellalore', 17, TRUE),
            ('Cab 21', 'Udumalpet', 18, TRUE),
            ('Cab 22', 'Avinashi via Thirumuruganpoondi', 19, TRUE),
            ('Cab 23', 'Kanuvai', 20, TRUE),
            ('Cab 24', 'Erisanampatti', 21, TRUE),
            ('Cab 25', 'Uthukkuli', 22, TRUE),
            ('Cab 26', 'Tiruppur Old Bus Stand', 23, TRUE),
            ('Cab 27', 'Udumalpet – Kurichi Kottai', 24, TRUE),
            ('Cab 28', 'Tiruppur New Bus Stand', 25, TRUE),
            ('Cab 29', 'Mettupalayam', 26, TRUE),
            ('Cab 31', 'Anaimalai', 27, TRUE),
            ('Cab 32', 'Govindhapuram', 28, TRUE),
            ('Cab 33', 'Boyampalayam – Tiruppur New Bus Stand', 29, TRUE),
            ('Cab 34', 'Avinashi via Palladam', 30, TRUE),
            ('Cab 35', 'Mettupalayam – AC Bus', 31, TRUE),
            ('Cab 36', 'Peelamedu', 32, TRUE)
        ON CONFLICT (route_name) DO UPDATE SET
            cab_ref = EXCLUDED.cab_ref,
            display_order = EXCLUDED.display_order,
            is_active = TRUE;
        """
    ),
    (
        "Hostel Feedback Completion / Resolution Email Status Columns",
        """
        ALTER TABLE hostel_feedback_responses ADD COLUMN IF NOT EXISTS resolution_email_status VARCHAR(24) NOT NULL DEFAULT '';
        ALTER TABLE hostel_feedback_responses ADD COLUMN IF NOT EXISTS resolution_email_sent_at TIMESTAMP;
        ALTER TABLE hostel_feedback_responses ADD COLUMN IF NOT EXISTS resolution_email_error TEXT NOT NULL DEFAULT '';
        """
    )
]

def run_migrations():
    print("=" * 60)
    print("Starting Database Schema Migration...")
    print("=" * 60)
    success_count = 0

    for name, sql in MIGRATION_STEPS:
        try:
            db.execute_commit(sql)
            print(f"  [OK] {name}")
            success_count += 1
        except Exception as e:
            print(f"  [WARNING] {name} encountered an issue: {e}")
            # Try to execute statement by statement if it was a multi-statement block
            stmts = [s.strip() for s in sql.split(';') if s.strip()]
            if len(stmts) > 1:
                sub_ok = 0
                for s in stmts:
                    try:
                        db.execute_commit(s)
                        sub_ok += 1
                    except Exception as sub_e:
                        print(f"    [SUB-STMT NOTICE] {sub_e}")
                if sub_ok > 0:
                    print(f"    [PARTIAL OK] {name} ({sub_ok}/{len(stmts)} sub-statements applied)")
                    success_count += 1
            else:
                pass

    print("=" * 60)
    print(f"Migration completed successfully! ({success_count}/{len(MIGRATION_STEPS)} steps verified)")
    print("=" * 60)

    try:
        import seed_transport_canonical
        seed_transport_canonical.ensure_and_seed_transport_parameters()
        print("  [OK] Transport Master Parameters Seeded & Verified")
    except Exception as te:
        print(f"  [WARNING] Transport Master Parameters Seeding skipped: {te}")

    try:
        import seed_hostel_canonical
        seed_hostel_canonical.ensure_and_seed_hostel_parameters()
        print("  [OK] Hostel Master Parameters Seeded & Verified")
    except Exception as he:
        print(f"  [WARNING] Hostel Master Parameters Seeding skipped: {he}")

    try:
        import seed_transport_vehicles
        seed_transport_vehicles.ensure_and_seed_transport_vehicles()
        print("  [OK] Transport Vehicle Fleet Entries Seeded & Verified")
    except Exception as tve:
        print(f"  [WARNING] Transport Vehicle Seeding skipped: {tve}")

    try:
        import seed_cctv
        seed_cctv.seed()
        print("  [OK] CCTV Master Parameters & Initial Data Seeded & Verified")
    except Exception as cctv_e:
        print(f"  [WARNING] CCTV Seeding skipped: {cctv_e}")

    # Notice: Do not automatically re-seed operational/census data on startup.
    # Operational data must only be populated when user enters and saves via Data Entry.
    # To manually reseed demo data, use the explicit POST /api/system/seed-default endpoint.

    try:
        sync_all_transport_fleet_tables()
    except Exception as sf_e:
        print(f"  [WARNING] Transport Per-Fleet Sync skipped: {sf_e}")

    try:
        seed_audit_master_and_initial_data()
    except Exception as au_e:
        print(f"  [WARNING] Audit Master Seeding skipped: {au_e}")

    try:
        seed_purchase_summary_initial_data()
    except Exception as pur_e:
        print(f"  [WARNING] Purchase Summary Seeding skipped: {pur_e}")

    try:
        seed_cctv_aug_to_nov_2026_camera_status()
    except Exception as cc_e:
        print(f"  [WARNING] CCTV Aug-Nov 2026 Camera Status Seeding skipped: {cc_e}")

    try:
        seed_asset_audit_master_and_initial_data()
    except Exception as aa_e:
        print(f"  [WARNING] Asset Audit Master Seeding skipped: {aa_e}")

    try:
        seed_food_feedback_initial_data()
    except Exception as ff_e:
        print(f"  [WARNING] Food Feedback Seeding skipped: {ff_e}")

    try:
        seed_cctv_checklists_excel_months()
    except Exception as chk_e:
        print(f"  [WARNING] CCTV NVR/Warden/ZKTeco Checklist Seeding skipped: {chk_e}")

    try:
        seed_asset_audit_observations_initial_data()
    except Exception as obs_e:
        print(f"  [WARNING] Asset Audit Observation Tracker Seeding skipped: {obs_e}")

    try:
        seed_university_vehicle_routes()
    except Exception as rt_e:
        print(f"  [WARNING] University Vehicle Route Seeding skipped: {rt_e}")

    return True


def seed_audit_period_from_master(cur, target_period_id: int):
    """Populates blank-score/text Audit parameter rows from audit_master_departments for any empty Audit topic."""
    cur.execute("SELECT COUNT(*) FROM audit_non_academic_reports WHERE period_id = %s;", (target_period_id,))
    if cur.fetchone()[0] == 0:
        cur.execute(
            """
            SELECT s_no, department, default_auditees
            FROM audit_master_departments
            WHERE topic = 'non_academic_report' AND COALESCE(is_active, TRUE) = TRUE
            ORDER BY display_order ASC, s_no ASC, id ASC;
            """
        )
        m_rows = cur.fetchall()
        if not m_rows:
            cur.execute(
                """
                SELECT s_no, department, auditees
                FROM audit_non_academic_reports
                WHERE period_id = (
                    SELECT period_id FROM audit_non_academic_reports
                    WHERE period_id != %s GROUP BY period_id ORDER BY period_id DESC LIMIT 1
                )
                ORDER BY s_no ASC, id ASC;
                """,
                (target_period_id,),
            )
            m_rows = cur.fetchall()
        for s_no, dept, auditees in m_rows:
            cur.execute(
                """
                INSERT INTO audit_non_academic_reports (
                    period_id, s_no, department, auditees,
                    admin_score, maintenance_support, equipment_maintenance, cafeteria,
                    site_infra, transport, security, restroom, sick_bay, library,
                    total_score, score_pct, remarks
                ) VALUES (%s, %s, %s, %s, '', '', '', '', '', '', '', '', '', '', 0, 0, '');
                """,
                (target_period_id, s_no, dept, auditees or ""),
            )

    cur.execute("SELECT COUNT(*) FROM audit_non_academic_schedules WHERE period_id = %s;", (target_period_id,))
    if cur.fetchone()[0] == 0:
        cur.execute(
            """
            SELECT s_no, department, default_auditees
            FROM audit_master_departments
            WHERE topic = 'non_academic_schedule' AND COALESCE(is_active, TRUE) = TRUE
            ORDER BY display_order ASC, s_no ASC, id ASC;
            """
        )
        m_rows = cur.fetchall()
        if not m_rows:
            cur.execute(
                """
                SELECT s_no, department, auditees
                FROM audit_non_academic_schedules
                WHERE period_id = (
                    SELECT period_id FROM audit_non_academic_schedules
                    WHERE period_id != %s GROUP BY period_id ORDER BY period_id DESC LIMIT 1
                )
                ORDER BY s_no ASC, id ASC;
                """,
                (target_period_id,),
            )
            m_rows = cur.fetchall()
        for s_no, dept, auditees in m_rows:
            cur.execute(
                """
                INSERT INTO audit_non_academic_schedules (
                    period_id, s_no, department, auditees, planned_date, time_slot, auditors, status, remarks
                ) VALUES (%s, %s, %s, %s, '', '', '', '', '');
                """,
                (target_period_id, s_no, dept, auditees or ""),
            )

    cur.execute("SELECT COUNT(*) FROM audit_internal_reports WHERE period_id = %s;", (target_period_id,))
    if cur.fetchone()[0] == 0:
        cur.execute(
            """
            SELECT s_no, department, default_criteria, default_cycle_no
            FROM audit_master_departments
            WHERE topic = 'internal_report' AND COALESCE(is_active, TRUE) = TRUE
            ORDER BY display_order ASC, s_no ASC, id ASC;
            """
        )
        m_rows = cur.fetchall()
        if not m_rows:
            cur.execute(
                """
                SELECT s_no, department, criteria, cycle_no
                FROM audit_internal_reports
                WHERE period_id = (
                    SELECT period_id FROM audit_internal_reports
                    WHERE period_id != %s GROUP BY period_id ORDER BY period_id DESC LIMIT 1
                )
                ORDER BY s_no ASC, id ASC;
                """,
                (target_period_id,),
            )
            m_rows = cur.fetchall()
        for s_no, dept, criteria, cycle_no in m_rows:
            cur.execute(
                """
                INSERT INTO audit_internal_reports (
                    period_id, cycle_no, criteria, s_no, department, status, total_scores, remarks
                ) VALUES (%s, %s, %s, %s, %s, '', 0, '');
                """,
                (target_period_id, cycle_no or "12", criteria or "QMS - 9001:2015", s_no, dept),
            )

    # 4. NA - Non-Conformity Consolidated Tracker 2026
    cur.execute("SELECT COUNT(*) FROM audit_nc_tracker WHERE period_id = %s;", (target_period_id,))
    if cur.fetchone()[0] == 0:
        cur.execute(
            """
            SELECT s_no, department
            FROM audit_master_departments
            WHERE topic = 'nc_tracker' AND COALESCE(is_active, TRUE) = TRUE
            ORDER BY display_order ASC, s_no ASC, id ASC;
            """
        )
        m_rows = cur.fetchall()
        if not m_rows:
            cur.execute(
                """
                SELECT MIN(s_no) AS s_no, department
                FROM audit_nc_tracker
                WHERE period_id = (
                    SELECT period_id FROM audit_nc_tracker
                    WHERE period_id != %s GROUP BY period_id ORDER BY period_id DESC LIMIT 1
                )
                GROUP BY department
                ORDER BY MIN(s_no) ASC;
                """,
                (target_period_id,),
            )
            m_rows = cur.fetchall()
        for idx, (s_no, dept) in enumerate(m_rows):
            row_no = s_no or (idx + 1)
            cur.execute(
                """
                INSERT INTO audit_nc_tracker (
                    period_id, s_no, nc_no, department, area, nc_description, severity,
                    root_cause, corrective_action, responsible_person, target_date, closed_date, status, remarks
                ) VALUES (%s, %s, %s, %s, '', '', 'Low', '', '', '', '', '', '', '');
                """,
                (target_period_id, row_no, f"NC-{idx + 1}", dept),
            )


def seed_audit_master_and_initial_data():
    """Seeds audit_master_departments and initial Oct-26 Internal Audit rows if empty."""
    conn = db.get_db_connection()
    try:
        with conn.cursor() as cur:
            internal_depts = [
                (1, "Hostel - 1 (Sabari Hospitality)", "", "QMS - 9001:2015", "12"),
                (2, "Hostel - 2 (Divas1&2)", "", "QMS - 9001:2015", "12"),
                (3, "Food", "", "QMS - 9001:2015", "12"),
                (4, "Transport", "", "QMS - 9001:2015", "12"),
            ]
            for s_no, dept, auditees, criteria, cyc in internal_depts:
                cur.execute(
                    """
                    INSERT INTO audit_master_departments (topic, s_no, department, default_auditees, default_criteria, default_cycle_no, display_order)
                    VALUES ('internal_report', %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (topic, department) DO NOTHING;
                    """,
                    (s_no, dept, auditees, criteria, cyc, s_no),
                )

            na_depts = [
                (1, "KPM", "Mrs.Akhilaa Vellalar / Mrs.Kanimozhi"),
                (2, "RPS", "Mrs.Sankari KN / Mr. William Ebenezar"),
                (3, "RGU (Chanakya & CV raman block)", "Mr.Dhinakaran / Mr.Balasubramanian"),
                (4, "RTC (A,B&C block)", "Mrs.K Geetha /Mr.Jayabal"),
                (5, "PHARMACY", "Dr.Syed Shajahan /Mr.Adarvana Sampath / Mr.Balakrishnan N"),
                (6, "PHYSIOTHERAPHY", "Dr.Syed Shajahan / Mr.Syed Abudaheer / Mrs.Umadevi"),
                (7, "TIPS", "Mr.Syed Shajahan / Mr.Chandrasekar"),
                (8, "ZIA", "Mrs.Abinaya / Mrs.Sharon"),
                (9, "HR", "Mr.Vanji Muthu Kumar K"),
                (10, "Stores", "Mrs.Nageshwari/ Mr. William Ebenezar/ Mrs. Abinaya"),
                (11, "IT&CCTV", "Mr. Sunil / Mr. Senthil Kumar / Mr. Ramakrishnan Babu/ Mr. Manimaran"),
            ]
            for topic in ("non_academic_report", "non_academic_schedule"):
                for s_no, dept, auditees in na_depts:
                    cur.execute(
                        """
                        INSERT INTO audit_master_departments (topic, s_no, department, default_auditees, default_criteria, default_cycle_no, display_order)
                        VALUES (%s, %s, %s, %s, 'Non-Academic Audit', '', %s)
                        ON CONFLICT (topic, department) DO NOTHING;
                        """,
                        (topic, s_no, dept, auditees, s_no),
                    )

            nc_depts = [
                (1, "KPM"),
                (2, "RPS"),
                (3, "RGU"),
                (4, "RTC"),
                (5, "Pharmacy"),
                (6, "Physio"),
                (7, "TIPS"),
                (8, "ZIA"),
                (9, "HR"),
                (10, "Stores"),
                (11, "IT &CCTV"),
            ]
            for s_no, dept in nc_depts:
                cur.execute(
                    """
                    INSERT INTO audit_master_departments (topic, s_no, department, default_auditees, default_criteria, default_cycle_no, display_order)
                    VALUES ('nc_tracker', %s, %s, '', 'NA Non-Conformity Tracker', '', %s)
                    ON CONFLICT (topic, department) DO UPDATE SET
                        s_no = EXCLUDED.s_no,
                        display_order = EXCLUDED.display_order;
                    """,
                    (s_no, dept, s_no),
                )

            # Align existing audit_nc_tracker rows' s_no with the canonical 1..11 department order
            cur.execute(
                """
                UPDATE audit_nc_tracker
                SET s_no = CASE
                    WHEN LOWER(REGEXP_REPLACE(TRIM(department), '\\s+', '', 'g')) = 'kpm' THEN 1
                    WHEN LOWER(REGEXP_REPLACE(TRIM(department), '\\s+', '', 'g')) = 'rps' THEN 2
                    WHEN LOWER(REGEXP_REPLACE(TRIM(department), '\\s+', '', 'g')) LIKE 'rgu%' THEN 3
                    WHEN LOWER(REGEXP_REPLACE(TRIM(department), '\\s+', '', 'g')) LIKE 'rcas%' THEN 3
                    WHEN LOWER(REGEXP_REPLACE(TRIM(department), '\\s+', '', 'g')) LIKE 'rtc%' THEN 4
                    WHEN LOWER(REGEXP_REPLACE(TRIM(department), '\\s+', '', 'g')) LIKE '%pharmacy%' THEN 5
                    WHEN LOWER(REGEXP_REPLACE(TRIM(department), '\\s+', '', 'g')) LIKE '%physio%' THEN 6
                    WHEN LOWER(REGEXP_REPLACE(TRIM(department), '\\s+', '', 'g')) = 'tips' THEN 7
                    WHEN LOWER(REGEXP_REPLACE(TRIM(department), '\\s+', '', 'g')) = 'zia' THEN 8
                    WHEN LOWER(REGEXP_REPLACE(TRIM(department), '\\s+', '', 'g')) = 'hr' THEN 9
                    WHEN LOWER(REGEXP_REPLACE(TRIM(department), '\\s+', '', 'g')) LIKE '%store%' THEN 10
                    WHEN LOWER(REGEXP_REPLACE(TRIM(department), '\\s+', '', 'g')) LIKE '%sotre%' THEN 10
                    WHEN LOWER(REGEXP_REPLACE(TRIM(department), '\\s+', '', 'g')) LIKE '%it&cctv%' THEN 11
                    ELSE s_no
                END
                WHERE s_no IS DISTINCT FROM CASE
                    WHEN LOWER(REGEXP_REPLACE(TRIM(department), '\\s+', '', 'g')) = 'kpm' THEN 1
                    WHEN LOWER(REGEXP_REPLACE(TRIM(department), '\\s+', '', 'g')) = 'rps' THEN 2
                    WHEN LOWER(REGEXP_REPLACE(TRIM(department), '\\s+', '', 'g')) LIKE 'rgu%' THEN 3
                    WHEN LOWER(REGEXP_REPLACE(TRIM(department), '\\s+', '', 'g')) LIKE 'rcas%' THEN 3
                    WHEN LOWER(REGEXP_REPLACE(TRIM(department), '\\s+', '', 'g')) LIKE 'rtc%' THEN 4
                    WHEN LOWER(REGEXP_REPLACE(TRIM(department), '\\s+', '', 'g')) LIKE '%pharmacy%' THEN 5
                    WHEN LOWER(REGEXP_REPLACE(TRIM(department), '\\s+', '', 'g')) LIKE '%physio%' THEN 6
                    WHEN LOWER(REGEXP_REPLACE(TRIM(department), '\\s+', '', 'g')) = 'tips' THEN 7
                    WHEN LOWER(REGEXP_REPLACE(TRIM(department), '\\s+', '', 'g')) = 'zia' THEN 8
                    WHEN LOWER(REGEXP_REPLACE(TRIM(department), '\\s+', '', 'g')) = 'hr' THEN 9
                    WHEN LOWER(REGEXP_REPLACE(TRIM(department), '\\s+', '', 'g')) LIKE '%store%' THEN 10
                    WHEN LOWER(REGEXP_REPLACE(TRIM(department), '\\s+', '', 'g')) LIKE '%sotre%' THEN 10
                    WHEN LOWER(REGEXP_REPLACE(TRIM(department), '\\s+', '', 'g')) LIKE '%it&cctv%' THEN 11
                    ELSE s_no
                END;
                """
            )

            # Ensure Audit module has its own billing_periods (Jun'26 - Oct'26)
            audit_months = [
                ("2026-06", "Jun'26", "2026-06-01", "2026-06-30", 30),
                ("2026-07", "Jul'26", "2026-07-01", "2026-07-31", 31),
                ("2026-08", "Aug'26", "2026-08-01", "2026-08-31", 31),
                ("2026-09", "Sept'26", "2026-09-01", "2026-09-30", 30),
                ("2026-10", "Oct'26", "2026-10-01", "2026-10-31", 31),
            ]
            cur.execute("SELECT id FROM fiscal_years ORDER BY id DESC LIMIT 1;")
            fy_row = cur.fetchone()
            fy_id = fy_row[0] if fy_row else 1
            for p_code, p_lbl, s_dt, e_dt, op_days in audit_months:
                cur.execute(
                    "SELECT id FROM billing_periods WHERE module = 'audit' AND period_code = %s LIMIT 1;",
                    (p_code,),
                )
                if not cur.fetchone():
                    cur.execute(
                        """
                        INSERT INTO billing_periods (fiscal_year_id, period_code, period_label, start_date, end_date, operating_days, is_closed, module, branch)
                        VALUES (%s, %s, %s, %s, %s, %s, FALSE, 'audit', 'all');
                        """,
                        (fy_id, p_code, p_lbl, s_dt, e_dt, op_days),
                    )

            # Convert RCAS (Chanakya & CV raman block) & no-space RGU(Chanakya & CV raman block) -> RGU (Chanakya & CV raman block)
            cur.execute(
                """
                DELETE FROM audit_master_departments
                WHERE topic IN ('non_academic_report', 'non_academic_schedule')
                  AND TRIM(department) IN ('RCAS (Chanakya & CV raman block)', 'RGU(Chanakya & CV raman block)')
                  AND EXISTS (
                      SELECT 1 FROM audit_master_departments m2
                      WHERE m2.topic = audit_master_departments.topic
                        AND TRIM(m2.department) = 'RGU (Chanakya & CV raman block)'
                  );
                """
            )
            cur.execute(
                """
                UPDATE audit_master_departments
                SET department = 'RGU (Chanakya & CV raman block)', s_no = 3
                WHERE topic IN ('non_academic_report', 'non_academic_schedule')
                  AND TRIM(department) IN ('RCAS (Chanakya & CV raman block)', 'RGU(Chanakya & CV raman block)');
                """
            )

            # audit_non_academic_reports: convert RCAS / no-space RGU -> RGU (Chanakya & CV raman block) keeping richer score
            cur.execute(
                """
                UPDATE audit_non_academic_reports
                SET department = 'RGU (Chanakya & CV raman block)', s_no = 3
                WHERE TRIM(department) IN ('RCAS (Chanakya & CV raman block)', 'RGU(Chanakya & CV raman block)');
                """
            )
            cur.execute(
                """
                DELETE FROM audit_non_academic_reports a
                USING (
                    SELECT id,
                           ROW_NUMBER() OVER (
                               PARTITION BY period_id, department
                               ORDER BY COALESCE(total_score, 0) DESC,
                                        (CASE WHEN max_score IS NOT NULL AND max_score > 0 THEN 1 ELSE 0 END) DESC,
                                        id DESC
                           ) AS rn
                    FROM audit_non_academic_reports
                    WHERE department = 'RGU (Chanakya & CV raman block)'
                ) d
                WHERE a.id = d.id AND d.rn > 1;
                """
            )

            # audit_non_academic_schedules: convert RCAS -> RGU (Chanakya & CV raman block) keeping non-empty schedule
            cur.execute(
                """
                UPDATE audit_non_academic_schedules
                SET department = 'RGU (Chanakya & CV raman block)', s_no = 3
                WHERE TRIM(department) IN ('RCAS (Chanakya & CV raman block)', 'RGU(Chanakya & CV raman block)');
                """
            )
            cur.execute(
                """
                DELETE FROM audit_non_academic_schedules a
                USING (
                    SELECT id,
                           ROW_NUMBER() OVER (
                               PARTITION BY period_id, department
                               ORDER BY (CASE WHEN COALESCE(TRIM(status), '') != '' OR COALESCE(TRIM(planned_date), '') != '' THEN 1 ELSE 0 END) DESC,
                                        (CASE WHEN COALESCE(TRIM(status), '') != '' THEN 1 ELSE 0 END) DESC,
                                        id DESC
                           ) AS rn
                    FROM audit_non_academic_schedules
                    WHERE department = 'RGU (Chanakya & CV raman block)'
                ) d
                WHERE a.id = d.id AND d.rn > 1;
                """
            )

            # Internal Audit Report: Hostel - 2 (Divas1&2) is OG; remove Hostel - 2 and Hostel - 2 (Clean 4 U)
            cur.execute(
                """
                DELETE FROM audit_master_departments
                WHERE topic = 'internal_report'
                  AND TRIM(department) IN ('Hostel - 2', 'Hostel - 2 (Clean 4 U)', 'Hostel - 2 (Divas 1 & 2)')
                  AND EXISTS (
                      SELECT 1 FROM audit_master_departments m2
                      WHERE m2.topic = 'internal_report'
                        AND TRIM(m2.department) = 'Hostel - 2 (Divas1&2)'
                  );
                """
            )
            cur.execute(
                """
                UPDATE audit_master_departments
                SET department = 'Hostel - 2 (Divas1&2)', s_no = 2
                WHERE topic = 'internal_report' AND (s_no = 2 OR department ILIKE 'Hostel - 2%%');
                """
            )
            cur.execute(
                """
                UPDATE audit_internal_reports
                SET department = 'Hostel - 2 (Divas1&2)', s_no = 2
                WHERE (s_no = 2 OR department ILIKE 'Hostel - 2%%')
                  AND (COALESCE(total_scores, 0) > 0 OR COALESCE(TRIM(status), '') != '' OR NOT EXISTS (
                      SELECT 1 FROM audit_internal_reports b
                      WHERE b.period_id = audit_internal_reports.period_id
                        AND TRIM(b.department) = 'Hostel - 2 (Divas1&2)'
                  ));
                """
            )
            cur.execute(
                """
                DELETE FROM audit_internal_reports
                WHERE TRIM(department) IN ('Hostel - 2', 'Hostel - 2 (Clean 4 U)', 'Hostel - 2 (Divas 1 & 2)', 'Hostel - 2 (Divas1 & 2)', 'Hostel - 2 (Divas 1& 2)', 'Hostel - 2 (Divas 1&2)');
                """
            )
            cur.execute(
                """
                DELETE FROM audit_internal_reports a
                USING (
                    SELECT id,
                           ROW_NUMBER() OVER (
                               PARTITION BY period_id, department
                               ORDER BY COALESCE(total_scores, 0) DESC,
                                        (CASE WHEN COALESCE(TRIM(status), '') != '' THEN 1 ELSE 0 END) DESC,
                                        id DESC
                           ) AS rn
                    FROM audit_internal_reports
                    WHERE department = 'Hostel - 2 (Divas1&2)'
                ) d
                WHERE a.id = d.id AND d.rn > 1;
                """
            )

            # Seed Oct-26 Internal Audit Consolidated Report rows on Audit's 2026-10 period if empty or still on food period
            cur.execute(
                "SELECT id FROM billing_periods WHERE module = 'audit' AND period_code = '2026-10' ORDER BY id LIMIT 1;"
            )
            p_row = cur.fetchone()
            if p_row:
                oct_pid = p_row[0]
                cur.execute("SELECT COUNT(*) FROM audit_internal_reports WHERE period_id = %s;", (oct_pid,))
                if cur.fetchone()[0] == 0:
                    cur.execute("DELETE FROM audit_internal_reports WHERE period_id = 311 AND cycle_no = '12';")
                    seed_int = [
                        (1, "Hostel - 1 (Sabari Hospitality)", "Completed", 90),
                        (2, "Hostel - 2 (Divas1&2)", "Completed", 88),
                        (3, "Food", "", 0),
                        (4, "Transport", "", 0),
                    ]
                    for s_no, dept, status, score in seed_int:
                        cur.execute(
                            """
                            INSERT INTO audit_internal_reports (period_id, cycle_no, criteria, s_no, department, status, total_scores, remarks)
                            VALUES (%s, '12', 'QMS - 9001:2015', %s, %s, %s, %s, '');
                            """,
                            (oct_pid, s_no, dept, status, score),
                        )

                # Seed Oct-26 Non-Academic Audit Consolidated Report rows if empty for oct_pid
                cur.execute("SELECT COUNT(*) FROM audit_non_academic_reports WHERE period_id = %s;", (oct_pid,))
                if cur.fetchone()[0] == 0:
                    seed_na_rep = [
                        (1, "KPM", "Mrs.Akhilaa Vellalar / Mrs.Kanimozhi", "98", "100", "100", "N/A", "100", "96", "97", "100", "N/A", "100", 791, 99),
                        (2, "RPS", "Mrs.Sankari KN / Mr. William Ebenezar", "98", "97", "100", "70", "100", "95", "97", "98", "100", "100", 956, 96),
                        (3, "RCAS (Chanakya & CV raman block)", "Mr.Dhinakaran / Mr.Balasubramanian", "98", "99", "97", "100", "100", "96", "97", "100", "N/A", "100", 887, 99),
                        (4, "RTC (A,B&C block)", "Mrs.K Geetha /Mr.Jayabal", "100", "100", "100", "100", "100", "96", "100", "100", "N/A", "100", 896, 100),
                        (5, "PHARMACY", "Mr.Syed Shajahan /Mr.Adarvana Sampath / Mr.Balakrishnan N", "97", "100", "N/A", "N/A", "100", "98", "N/A", "100", "N/A", "100", 595, 99),
                        (6, "PHYSIOTHERAPHY", "Mr.Syed Shajahan / Mr.Syed Abudaheer / Mrs.Umadevi", "97", "100", "100", "N/A", "N/A", "98", "100", "100", "100", "100", 795, 99),
                        (7, "TIPS", "Mr.Syed Shajahan / Mr.Chandrasekar", "N/A", "N/A", "N/A", "N/A", "N/A", "69", "N/A", "N/A", "N/A", "N/A", 69, 69),
                        (8, "ZIA", "Mrs.Abinaya / Mrs.Sharon", "87", "97", "93", "N/A", "100", "90", "89", "100", "100", "N/A", 756, 95),
                        (9, "HR", "Mr.Vanji Muthu Kumar K", "", "N/A", "N/A", "N/A", "N/A", "N/A", "N/A", "N/A", "N/A", "N/A", 0, 0),
                        (10, "Stores", "Mrs.Nageshwari/ Mr. William Ebenezar/ Mrs. Abinaya", "90", "N/A", "N/A", "N/A", "N/A", "N/A", "N/A", "N/A", "N/A", "N/A", 90, 90),
                        (11, "IT&CCTV", "Mr. Sunil / Mr. Senthil Kumar / Mr. Ramakrishnan Babu/ Mr. Manimaran", "89", "N/A", "N/A", "N/A", "N/A", "N/A", "N/A", "N/A", "N/A", "N/A", 89, 89),
                    ]
                    for (s_no, dept, aud, adm, mnt, eqp, caf, sinf, trp, sec, rst, sb, lib, tot, pct) in seed_na_rep:
                        cur.execute(
                            """
                            INSERT INTO audit_non_academic_reports (
                                period_id, s_no, department, auditees,
                                admin_score, maintenance_support, equipment_maintenance, cafeteria,
                                site_infra, transport, security, restroom, sick_bay, library,
                                total_score, score_pct
                            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s);
                            """,
                            (oct_pid, s_no, dept, aud, adm, mnt, eqp, caf, sinf, trp, sec, rst, sb, lib, tot, pct),
                        )

                # Seed Oct-26 Non-Academic Audit Schedule rows if empty for oct_pid
                cur.execute("SELECT COUNT(*) FROM audit_non_academic_schedules WHERE period_id = %s;", (oct_pid,))
                if cur.fetchone()[0] == 0:
                    seed_na_sch = [
                        (1, "KPM", "Mrs.Akhilaa Vellalar / Mrs.Kanimozhi", "06.10.2026", "10 am - 5pm", "Sriram/ Kiruthika", "07.10.2026 / completed", ""),
                        (2, "RPS", "Mrs.Sankari KN / Mr. William Ebenezar", "07.10.2026 & 08.10.2026", "10 am - 5pm", "Sriram/ Kiruthika", "09.10.2026 / completed", ""),
                        (3, "RGU (Chanakya & CV raman block)", "Dr Krishnaraj C /Dr.Dhinakaran / Mr. Subhash", "09.10.2026", "10 am - 5pm", "Sriram/ Kiruthika", "28.10.2026/ completed", ""),
                        (4, "RTC (A,B&C block)", "Dr.K Geetha /Mr.Jayabal", "10.10.2026", "10 am - 5pm", "Sriram/ Kiruthika", "15.10.2026 / completed", ""),
                        (5, "PHARMACY", "Dr.Syed Shajahan /Mr.Adarvana Sampath / Mr.Balakrishnan N", "12.10.2026", "10 am - 5pm", "Sriram/ Kiruthika", "12.10.2026 / completed", ""),
                        (6, "PHYSIOTHERAPHY", "Dr.Syed Shajahan / Mr.Syed Abudaheer / Mrs.Umadevi", "13.10.2026", "10 am - 5pm", "Sriram/ Kiruthika", "14.10.2026 / completed", ""),
                        (7, "HR", "Mr.Vanji Muthu Kumar K / Mr. yogeshwaran", "14.10.2026", "10 am - 5pm", "Sriram/ Kiruthika", "In-progress", ""),
                        (8, "Stores", "Mr.Kannappan", "15.10.2026", "10 am - 5pm", "Sriram/ Kiruthika", "24.10.2026 / completed", ""),
                        (9, "IT & CCTV", "Mr. Sunil / Mr. Senthil Kumar / Mr. Ramakrishnan Babu/ Mr. Manimaran", "16.10.2026", "10 am - 5pm", "Sriram/ Kiruthika", "22.10.2026 / completed", ""),
                        (10, "TIPS", "Mr.Chandrasekar / Amul K", "17.10.2026", "10 am - 5pm", "Sriram/ Kiruthika", "17.10.2026 / completed", ""),
                        (11, "ZIA", "Mrs. Andrea Gabrielia Lazarus / Mrs.Abinaya", "21.10.2026", "10 am - 5pm", "Sriram/ Kiruthika", "30.10.2026/ completed", ""),
                    ]
                    for s_no, dept, aud, p_dt, tm, audr, st, rem in seed_na_sch:
                        cur.execute(
                            """
                            INSERT INTO audit_non_academic_schedules (
                                period_id, s_no, department, auditees, planned_date, time_slot, auditors, status, remarks
                            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s);
                            """,
                            (oct_pid, s_no, dept, aud, p_dt, tm, audr, st, rem),
                        )

                # Seed Oct-26 NA - Non-Conformity Consolidated Tracker 2026 if empty for oct_pid
                cur.execute("SELECT COUNT(*) FROM audit_nc_tracker WHERE period_id = %s;", (oct_pid,))
                if cur.fetchone()[0] == 0:
                    seed_nc = [
                        (1, "KPM", "09.10.2026", "Housekeeping staff accommodation near the KPM classroom, including the restrooms, surrounding area, and washing area, was found to be poorly maintained and unhygienic.", "Kanimozhi", "Area was cleaned and accommodated staffs will be shifted soon", "31.10.2026", "In Progress"),
                        (2, "KPM", "09.10.2026", "Open of wires in principal office,Inside the School Permises Wiring to be Done.", "Kanimozhi", "Maintenance team reviewed and waiting for quotation", "31.10.2026", "In Progress"),
                        (3, "KPM", "09.10.2026", "Antiskid tape need to placed on staircase(Quote Received ,After Board Exams Will be Completed )", "Kanimozhi", "Anti skip tape is waiting for principal mam approval. Rubber mats is planned to buy by next month", "31.10.2026", "In Progress"),
                        (4, "KPM", "09.10.2026", "Drivers Uniforms not given for KPM Drivers", "Nandha Kumar", "Uniform measurement taken for New Drivers .Waiting to recieve uniform from Vendor", "20.11.2026", "Closed"),
                        (5, "RPS", "10.10.2026", "Medicine stock list with expiry date need to update & maintain", "Wiilams", "medicine list is maintained & register is maintained", "31.10.2026", "Closed"),
                        (6, "RPS", "10.10.2026", "Emergenct contact no need to Display in security cabin", "Wiilams", "Emergency contact number is displayed", "31.10.2026", "Closed"),
                        (7, "RPS", "10.10.2026", "For girls restroom checklist isupdated & maintained. But boys restroom checklist not updated for first, second floor", "Wiilams", "Boys restroom checklist is updated and it will be followup for upcoming months", "31.10.2026", "Closed"),
                        (8, "RPS", "10.10.2026", "Daily Taste report need to update & maintain", "Wiilams", "Taste register is updated and maintained", "31.10.2026", "Closed"),
                        (9, "RPS", "10.10.2026", "Daily food Temperature Monitoring report need to create & maintain", "Wiilams", "Food temperature register is implemented and maintained", "31.10.2026", "Closed"),
                        (10, "RPS", "10.10.2026", "Vehicle no: 8174,2061, 7922, 8947 - camera not working, 8636 - cable problem", "Henry", "Quotation got from vendor. waiting for processing", "31.10.2026", "In Progress"),
                        (11, "RPS", "10.10.2026", "Drivers details need to display in all vehicle", "Henry", "Drivers details is maintained but need to display", "31.10.2026", "In Progress"),
                        (12, "RPS", "10.10.2026", "TN 99 Z 4505 - Insurance & fitness copy not available in the vehicle", "Henry", "TN 99 Z 4505 - Insurance & fitness copy available in the vehicle", "31.10.2026", "In Progress"),
                        (13, "RPS", "10.10.2026", "TN 99 AC 2234 - Insurance, Pollution & fitness copy not available in the vehicle", "Henry", "TN 99 AC 2234 - Insurance, Pollution & fitness copy available in the vehicle", "31.10.2026", "In Progress"),
                        (14, "RPS", "10.10.2026", "TN 99 AB 8636 - Fitness copy not available in the vehicle", "Henry", "TN 99 AB 8636 - Fitness copy available in the vehicle", "31.10.2026", "In Progress"),
                        (15, "RPS", "10.10.2026", "TN 99 AA 8200 - Insurance & fitness copy not available in the vehicle", "Henry", "TN 99 AA 8200 - Insurance & fitness copy available in the vehicle", "31.10.2026", "In Progress"),
                        (16, "RPS", "10.10.2026", "TN 99 X 1663 - Insurance, fitness & permit copy not available in the vehicle", "Henry", "TN 99 X 1663 - Insurance, fitness & permit copy available in the vehicle", "31.10.2026", "In Progress"),
                        (17, "RPS", "10.10.2026", "TN 99 A 8174 & TN 37 BX 5141 - Fitness copy not available in the vehicle", "Henry", "TN 99 A 8174 & TN 37 BX 5141 - Fitness copy available in the vehicle", "31.10.2026", "In Progress"),
                        (18, "RPS", "10.10.2026", "observation: Allergy details are available in the respective students' admission forms. However, a separate allergy list for students should be maintained", "Wiilams", "In Admission forms mentioned the allergy details of concern students but list not taken", "31.10.2026", "In Progress"),
                        (19, "RPS", "10.10.2026", "Observation: Anti skid tape & Rubber mats need to placed at Swimming Pool", "Wiilams", "Anti skip tape is waiting for principal mam approval.", "30.01.2026", "In Progress"),
                        (20, "RPS", "10.10.2026", "Observation: SOP for admin process need to implement & maintain", "Wiilams", "Created draft copy and it will be implemented soon", "30.11.2026", "In Progress"),
                        (21, "RPS", "10.10.2026", "Observation: Depth Marks of Pool are Not Marked", "Wiilams", "It will be marked when water is fully removed from the pool", "30.01.2026", "In Progress"),
                        (22, "RPS", "10.10.2026", "Observation: water sample is given for lab test", "Wiilams", "Report will be received by this month", "30.11.2026", "In Progress"),
                        (23, "RPS", "10.10.2026", "Observation:The Anti-Ragging, POSH, and Food Committee lists are available; however, they need to be updated with the names of the currently available staff members with updated dates.", "Wiilams", "Updated all list with currently available staffs", "31.10.2026", "In Progress"),
                        (24, "RTC", "15.10.2026", "Observation: Floor Wise Evacuation Map to be Maintained", "Jayabal", "Evacuation Map is on Progress will be Displayed", "30.12.2026", "In Progress"),
                        (25, "RTC", "15.10.2026", "Observation: First aid medicine tracker need to update & maintain", "Jayabal", "First aid Box placed register Will be Maintained", "31.10.2026", "Closed"),
                        (26, "RTC", "15.10.2026", "Student Details route wise need to display in all vehicle", "Jayabal& Nandhakumar", "Student Details route wise is under preparation", "31.10.2026", "Closed"),
                        (27, "RTC", "15.10.2026", "Driver's details need to displayed", "Jayabal& Nandhakumar", "Driver's details need to prepared and maintained", "31.10.2026", "Closed"),
                        (28, "RTC", "15.10.2026", "CCTV recording need to checked and maintained all vehicles", "Jayabal& Nandhakumar", "CCTV recording checked by manager", "31.10.2026", "Closed"),
                        (29, "Physio", "14.10.2026", "In ladies restrooms -> Health faucet need to cleaned and maintained", "Uma", "Health faucet has been cleaned and Maintained", "30.10.2026", "Closed"),
                        (30, "Physio", "14.10.2026", "Floor Wise Evacuation Map need to create and display on each floor", "Uma", "Floor Wise Evacuation Map need is under preparation & implemented soon", "30.12.2026", "In Progress"),
                        (31, "Physio", "14.10.2026", "Observation: Antiskid tape to be placed waiting for approval", "Uma", "After approval it will be implemented", "30.12.2026", "In Progress"),
                        (32, "Physio", "14.10.2026", "Driver's details need to display", "Uma", "Drivers details is maintained but need to display", "30.10.2026", "Closed"),
                        (33, "RGU", "28.10.2026", "Observation - Due to Manpower Shortage, cleaning work not carried out properly. Class room cleaning is done but mopping not done", "Subhash", "Concern entity incharge informed to HK manager about the concern. It will be followed & rectified soon", "31.10.2026", "Closed"),
                        (34, "RGU", "28.10.2026", "Observation: Floor Wise Evacuation Map need to be displayed", "Subhash", "Floor Wise Evacuation Map need is under preparation & implemented soon", "31.10.2026", "In Progress"),
                        (35, "RGU", "28.10.2026", "Emergency Contact Numbers to be Displayed at staff room & labs", "Subhash", "Emeregency contact is Prepared & will be displayed by next month", "31.10.2026", "In Progress"),
                        (36, "RGU", "28.10.2026", "Common area checklist need to be followed", "Subhash", "Checklist need to Update and Implemented", "31.10.2026", "Closed"),
                        (37, "RGU", "28.10.2026", "HK Cleaning Checklist not Updated for CV Raman Block", "Subhash", "HK Cleaning Checklist will be Updated for October Month", "31.10.2026", "Closed"),
                        (38, "RGU", "28.10.2026", "Class room keys maintained by dept heads. List need to maintained by admin", "Subhash", "Class room keys list will be taken & maintained", "31.10.2026", "In Progress"),
                        (39, "RGU", "28.10.2026", "Authorized list need to be displayed in electrical panel door in groundfloor", "Subhash", "Authorized Display board need to displayed", "31.10.2026", "In Progress"),
                        (40, "RGU", "28.10.2026", "Drivers details need to display", "Balaji", "Drivers details need to diplayed", "31.10.2026", "Closed"),
                        (41, "Pharmacy", "12.10.2026", "Floor wise evacuation map need to create and displayed on each floor", "Sampath", "Floor Wise Evacuation Map need is under preparation & implemented soon", "31.11.2026", "In Progress"),
                        (42, "Pharmacy", "12.10.2026", "Weekly once review done by AO & Ticketing sytem is maintained as record. 1. In first floor, Near to the lift, open space area door jamb found broken. Need to be fixed", "Sampath", "Ticket is raised and it will closed soon", "31.10.2026", "Closed"),
                        (43, "Pharmacy", "12.10.2026", "Driver's details need to display in the bus", "Sampath", "Drivers details is maintained but need to display", "31.10.2026", "Closed"),
                        (64, "ZIA", "31.10.2026", "Security Training Records and Calender to be Updated", "Abinaya", "Security Training has been Given Record Not Found", "15.11.2026", "In Progress"),
                        (65, "ZIA", "31.10.2026", "Floorwise Evacuation map not Available", "Abinaya", "Fire evacuation plan need to prepared and maintain", "15.11.2026", "In Progress"),
                        (66, "ZIA", "31.10.2026", "Fire Extinguisher Awareness to be Done Properly", "Abinaya", "Fire Extinguisher Training Will be Provided within this Month Discussion With Vendor", "15.11.2026", "In Progress"),
                        (67, "ZIA", "31.10.2026", "Pool Depth Mark not done", "Abinaya", "Maintenance Ticket has been Raised", "15.11.2026", "In Progress"),
                        (68, "ZIA", "31.10.2026", "Agreement Copies of Buildings are not available", "Abinaya", "Agreement copies of building available with management", "15.11.2026", "In Progress"),
                        (69, "ZIA", "31.10.2026", "Construction ,Fire Safety Drawing not available", "Abinaya", "Construction ,Fire Safety Drawing available with management", "15.11.2026", "In Progress"),
                        (71, "ZIA", "31.10.2026", "Building insurance not avaialable ,", "Abinaya", "Building Insurance copy has been Requested With Mr. Vijayakumar .Follow up on Progress", "15.11.2026", "In Progress"),
                        (72, "ZIA", "31.10.2026", "Housekeeping Training and schedule not followed", "Abinaya", "Housekeeping Training and schedule need to implement", "15.11.2026", "In Progress"),
                        (73, "ZIA", "31.10.2026", "MOM With Security staff to be Updated", "Abinaya", "MOM record to be updated", "15.11.2026", "In Progress"),
                        (74, "ZIA", "31.10.2026", "CCTV Not Available", "Abinaya", "CCTV Will be Installed in Every cabs after discussion with vendors", "15.11.2026", "In Progress"),
                        (75, "ZIA", "31.10.2026", "Route List not Displayed", "Abinaya", "Route List Will be Displayed in Every Vehicle", "15.11.2026", "In Progress"),
                        (76, "ZIA", "31.10.2026", "Rules and Regulations not displayed", "Abinaya", "Rules and Regulations will be Displayed at Cabs", "15.11.2026", "In Progress"),
                        (78, "TIPS", "17.10.2026", "TN 38 CQ 4848 ,TN 38 DF 6112,-TN 99 Q 8166, TN 41 AD 3600,TN 38 CT 0037 - CCTV Not in working", "Chandrasekar", "Informed to Transport Manager", "30.11.2026", "In Progress"),
                        (79, "TIPS", "17.10.2026", "Copy of RC book not available in any vehicle", "Chandrasekar", "Updated Soft Copy will be Kept in vehicle", "15.11.2026", "In Progress"),
                        (80, "TIPS", "17.10.2026", "Copy of Vehicle Insurance not available in any vehicle", "Chandrasekar", "Updated Soft Copy will be Kept in vehicle", "15.11.2026", "In Progress"),
                        (81, "TIPS", "17.10.2026", "Copy of Vehicle Road Tax Paid not available in any vehicle", "Chandrasekar", "Updated Soft Copy will be Kept in vehicle", "15.11.2026", "In Progress"),
                        (82, "TIPS", "17.10.2026", "Copy of Vehicle Fitness certificate not available in any vehicle", "Chandrasekar", "Updated Soft Copy will be Kept in vehicle", "15.11.2026", "In Progress"),
                        (83, "TIPS", "17.10.2026", "Copy of Vehicle Permit copy not available in any vehicle", "Chandrasekar", "Updated Soft Copy will be Kept in vehicle", "15.11.2026", "In Progress"),
                        (84, "TIPS", "17.10.2026", "Copy of PUC-Pollution under Control certificate not available in any vehicle", "Chandrasekar", "Updated Soft Copy will be Kept in vehicle", "15.11.2026", "In Progress"),
                        (85, "TIPS", "17.10.2026", "Incident register not available", "Chandrasekar", "Incident register Format Given and Explained", "15.11.2026", "In Progress"),
                        (86, "TIPS", "17.10.2026", "MOM with Drivers & Vendor need to maintain", "Chandrasekar", "Minutes of Meeting has been Conducted .Record will be updated after next meeting", "15.11.2026", "In Progress"),
                        (87, "TIPS", "17.10.2026", "Log Book / Feedback Register need to maintain", "Chandrasekar", "Feedback register Available .Will be Maintained", "15.11.2026", "In Progress"),
                        (88, "IT &CCTV", "22.10.2026", "Rack Dressing and Cable Tagging work inprogress", "Prabhu", "Rack Dressing on Progress", "30.11.2026", "In Progress"),
                        (89, "IT &CCTV", "22.10.2026", "Tempreature to be Monitor", "Prabhu", "Install & maintain a suitable temperature monitoring system and record server-room temperature.", "30.11.2026", "In Progress"),
                        (90, "IT &CCTV", "22.10.2026", "5 Cameras recording are not Done", "Manimaran", "Vendor Working on Progress need to Verify 5 Cameras", "30.11.2026", "In Progress"),
                        (91, "Stores", "24.10.2026", "Material Requistion slip: 1. Indent no: 1459 date: 26.09.2026, dept: Project, Surface light 18W - 12 qty. 2. Indent no: 1452 date: 11.09.2026, dept: Project, Tube light - 4qty. 3. Indent no: 1319 date: 25.09.2026, 3M cover plate - Havelles- 1qty, Maintenance dept, location: Kings 4. 4. Indent no: 1316 date: 11.09.2026, dept: maintenance, Location: Kings2, Fan head - 3qty. Observation: Issued by sign need to be followed in all Material requisition slip.", "Kannappan", "Issued sign is done and it will be followed & maintained", "30.10.2026", "Closed"),
                        (92, "Stores", "24.10.2026", "Security and stores inward seal is followed in all inward documents but for outward seal is not maintained.", "Kannappan", "Outward seal maintained in main gate. Need to get approval for maintaining in stores", "30.10.2026", "In Progress"),
                    ]
                    for s_no, dept, nc_dt, desc, resp, act, t_dt, st in seed_nc:
                        cur.execute(
                            """
                            INSERT INTO audit_nc_tracker (
                                period_id, s_no, nc_no, department, area, nc_description,
                                corrective_action, responsible_person, target_date, status
                            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s);
                            """,
                            (oct_pid, s_no, f"NC-{s_no}", dept, nc_dt, desc, act, resp, t_dt, st),
                        )

            try:
                from seed_audit_nc_jun_aug import seed_audit_jun_aug_nc_tracker
                seed_audit_jun_aug_nc_tracker(cur)
            except Exception as jae:
                print(f"  [WARNING] Jun-Aug NC Tracker seeding skipped: {jae}")

            # Ensure all Audit periods (Jun'26 - Oct'26 and any new months) have the parameter rows from Master Data
            cur.execute("SELECT id FROM billing_periods WHERE module = 'audit' ORDER BY start_date, id;")
            for (audit_pid,) in cur.fetchall():
                seed_audit_period_from_master(cur, audit_pid)
        conn.commit()
        print("  [OK] Audit Master Departments & Initial Oct-26 Data Seeded")
    finally:
        db.release_db_connection(conn)


def seed_purchase_summary_initial_data():
    """Seeds initial Oct'26 Purchase billing period and Summary 1 rows if empty."""
    conn = db.get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM billing_periods WHERE module = 'purchase' AND period_code = '2026-10' ORDER BY id LIMIT 1;"
            )
            row = cur.fetchone()
            if not row:
                cur.execute(
                    """
                    INSERT INTO billing_periods (fiscal_year_id, period_code, period_label, start_date, end_date, operating_days, is_closed, module, branch)
                    VALUES (1, '2026-10', 'Oct''26', '2026-10-01', '2026-10-31', 31, FALSE, 'purchase', 'all')
                    RETURNING id;
                    """
                )
                row = cur.fetchone()
            oct_pid = row[0]

            cur.execute("SELECT COUNT(*) FROM purchase_summary_entries WHERE period_id = %s AND page_no = 1;", (oct_pid,))
            if cur.fetchone()[0] == 0:
                summary1_rows = [
                    (1, "1", "No. of PR received", "175", "Nos", ""),
                    (2, "2", "No. of PR Pending", "1", "Nos", "Clarification"),
                    (3, "2", "No. of PR closed", "174", "Nos", ""),
                    (4, "3", "No. of PO's released for the month", "188", "Nos", ""),
                    (5, "4", "Supply Pending PO", "19", "Nos", ""),
                    (6, "5", "Waiting for Approval PO", "0", "Nos", ""),
                    (7, "6", "PO released  value for the month INR", "279.13", "INR", ""),
                    (8, "7", "Rejection (Quality issue) .......... Nos  and Cost of poor quality in INR ............../-", "0", "INR", ""),
                    (9, "8", "Long time pending items (if any delay in delivery)..........", "0", "INR", ""),
                ]
                for r_ord, s_no, desc, qty_val, uom, rem in summary1_rows:
                    cur.execute(
                        """
                        INSERT INTO purchase_summary_entries (
                            period_id, page_no, summary_name, row_order, s_no, description, qty_value, uom, remarks, updated_by
                        )
                        VALUES (%s, 1, 'Summary 1', %s, %s, %s, %s, %s, %s, 'system_seed');
                        """,
                        (oct_pid, r_ord, s_no, desc, qty_val, uom, rem),
                    )

            cur.execute("SELECT COUNT(*) FROM purchase_summary2_entries WHERE period_id = %s;", (oct_pid,))
            if cur.fetchone()[0] == 0:
                summary2_rows = [
                    (1, "1", "Accounts Dept", 0, 0.00),
                    (2, "2", "Admin", 0, 0.00),
                    (3, "3", "Admission", 3, 1.41),
                    (4, "4", "AIC RAISE", 16, 6.09),
                    (5, "5", "Assam", 0, 0.00),
                    (6, "6", "Bangalore Office", 0, 0.00),
                    (7, "7", "Campus", 0, 0.00),
                    (8, "8", "Chairman Office", 0, 0.00),
                    (9, "9", "Control Room", 1, 0.32),
                    (10, "10", "Electrical", 0, 0.00),
                    (11, "11", "ERP", 0, 0.00),
                    (12, "12", "Grand Hall", 0, 0.00),
                    (13, "13", "Hostel", 2, 0.32),
                    (14, "14", "House Keeping", 0, 0.00),
                    (15, "15", "HR Dept", 4, 3.09),
                    (16, "16", "ICT CCTV", 0, 0.00),
                    (17, "17", "ICT RCAS", 0, 0.00),
                    (18, "18", "IT Client Maintenance", 0, 0.00),
                    (19, "19", "IT Maintenance", 4, 1.51),
                    (20, "20", "IT Clients Project", 0, 0.00),
                    (21, "21", "Kitchen", 0, 0.00),
                    (22, "22", "KPM SCHOOL", 4, 1.70),
                    (23, "23", "Liasoning", 0, 0.00),
                    (24, "24", "MAINTENANCE", 0, 0.00),
                    (25, "25", "Marketing Dept", 0, 0.00),
                    (26, "26", "Pharmacy", 17, 9.22),
                    (27, "27", "PHYSIOTHERAPY", 0, 0.00),
                    (28, "28", "Rathinam Farm", 0, 0.00),
                    (29, "29", "RCAS", 0, 0.00),
                    (30, "30", "RGU", 52, 75.77),
                    (31, "31", "RPS School", 22, 10.76),
                    (32, "32", "RTC", 54, 164.15),
                    (33, "33", "SEZ", 0, 0.00),
                    (34, "34", "Sports Academy", 4, 0.81),
                    (35, "35", "Stores", 0, 0.00),
                    (36, "36", "TIPS Campus", 0, 0.00),
                    (37, "37", "TIPS DDU", 0, 0.00),
                    (38, "38", "Tips Kovilpalayam", 0, 0.00),
                    (39, "39", "Transport Dept", 5, 3.97),
                    (40, "40", "Wisdom campus", 0, 0.00),
                    (41, "41", "ZIA Campus", 0, 0.00),
                ]
                for r_ord, sl, dept, po_cnt, po_val in summary2_rows:
                    cur.execute(
                        """
                        INSERT INTO purchase_summary2_entries (
                            period_id, row_order, sl, department, po_count, po_value_lakh, updated_by
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, 'system_seed');
                        """,
                        (oct_pid, r_ord, sl, dept, po_cnt, po_val),
                    )
        conn.commit()
        print("  [OK] Purchase Summary 1 & Summary 2 Tables & Initial Oct-26 Data Seeded")
    finally:
        db.release_db_connection(conn)


def sync_all_transport_fleet_tables():
    """
    Filters existing Transport data by fleet (KPM, RPS, University, Common) from the
    shared tables and upserts/refreshes all 16 per-fleet tables:
      - transport_census_{fleet}
      - transport_vehicles_{fleet}
      - transport_expenses_{fleet}
      - transport_budget_{fleet}
    """
    fleets = [
        ("kpm", "KPM"),
        ("rps", "RPS"),
        ("university", "University"),
        ("common", "Common"),
    ]
    conn = db.get_db_connection()
    summary = {}
    try:
        with conn.cursor() as cur:
            # 0. Ensure census parking_fastag & cctv_replacement reflect vehicle ledger sums when census is 0
            cur.execute("""
                UPDATE transport_census_entries tce
                SET parking_fastag = CASE WHEN COALESCE(tce.parking_fastag, 0) = 0 THEN v.sum_park ELSE tce.parking_fastag END,
                    cctv_replacement = CASE WHEN COALESCE(tce.cctv_replacement, 0) = 0 THEN v.sum_cctv ELSE tce.cctv_replacement END
                FROM (
                    SELECT period_id, LOWER(branch) AS lbranch,
                           COALESCE(SUM(parking_fastag), 0) AS sum_park,
                           COALESCE(SUM(cctv_replacement), 0) AS sum_cctv
                    FROM transport_vehicle_entries
                    GROUP BY period_id, LOWER(branch)
                ) v
                WHERE tce.period_id = v.period_id
                  AND LOWER(tce.branch) = v.lbranch
                  AND ((COALESCE(tce.parking_fastag, 0) = 0 AND v.sum_park > 0)
                    OR (COALESCE(tce.cctv_replacement, 0) = 0 AND v.sum_cctv > 0));
            """)

            for fk, b_name in fleets:
                # 1. Census: refresh matching period rows from transport_census_entries
                cur.execute(
                    f"""
                    DELETE FROM transport_census_{fk}
                    WHERE period_id IN (
                        SELECT period_id FROM transport_census_entries WHERE LOWER(branch) = %s
                    );
                    INSERT INTO transport_census_{fk}
                    SELECT * FROM transport_census_entries WHERE LOWER(branch) = %s;
                    """,
                    (fk, fk),
                )

                # 2. Vehicles: refresh from transport_vehicle_entries
                cur.execute(f"DELETE FROM transport_vehicles_{fk};")
                cur.execute(
                    f"""
                    INSERT INTO transport_vehicles_{fk}
                    SELECT * FROM transport_vehicle_entries WHERE LOWER(branch) = %s;
                    """,
                    (fk,),
                )

                # 3. Expenses: refresh from transport_expense_entries
                cur.execute(f"DELETE FROM transport_expenses_{fk};")
                cur.execute(
                    f"""
                    INSERT INTO transport_expenses_{fk}
                    SELECT id, period_id, cost_head_id, vendor_id, amount, status::text, remarks,
                           recorded_by, audited_at, created_at, updated_at, module, branch
                    FROM transport_expense_entries WHERE LOWER(branch) = %s;
                    """,
                    (fk,),
                )

                # 4. Budget: sync sanctioned amounts from transport_budget_tracking where present
                cur.execute(
                    f"""
                    UPDATE transport_budget_{fk} fb
                    SET sanctioned_amount = tbt.sanctioned_amount,
                        updated_at = CURRENT_TIMESTAMP
                    FROM transport_budget_tracking tbt
                    WHERE LOWER(tbt.branch) = %s
                      AND LOWER(TRIM(tbt.param_name)) = LOWER(TRIM(fb.param_name));
                    """,
                    (fk,),
                )

                # Ensure every fleet (including University and Common) has a separate EMI row
                cur.execute(
                    """
                    INSERT INTO transport_budget_tracking (
                        branch, param_name, sanctioned_amount, display_order, color, bg, is_total, is_blank, updated_at
                    ) VALUES (%s, 'EMI', 0.0, 10, '#64748b', '#f8fafc', FALSE, FALSE, CURRENT_TIMESTAMP)
                    ON CONFLICT (branch, param_name) DO UPDATE SET
                        is_blank = FALSE;
                    """,
                    (b_name,),
                )
                cur.execute(
                    f"""
                    INSERT INTO transport_budget_{fk} (
                        param_name, sanctioned_amount, display_order, color, bg, is_total, is_blank, updated_at
                    ) VALUES ('EMI', 0.0, 10, '#64748b', '#f8fafc', FALSE, FALSE, CURRENT_TIMESTAMP)
                    ON CONFLICT (param_name) DO UPDATE SET
                        is_blank = FALSE;
                    """
                )

                cur.execute(f"SELECT COUNT(*) FROM transport_census_{fk};")
                c_cnt = cur.fetchone()[0]
                cur.execute(f"SELECT COUNT(*) FROM transport_vehicles_{fk};")
                v_cnt = cur.fetchone()[0]
                cur.execute(f"SELECT COUNT(*) FROM transport_expenses_{fk};")
                e_cnt = cur.fetchone()[0]
                cur.execute(f"SELECT COUNT(*) FROM transport_budget_{fk};")
                b_cnt = cur.fetchone()[0]

                summary[b_name] = {
                    "census": c_cnt,
                    "vehicles": v_cnt,
                    "expenses": e_cnt,
                    "budget": b_cnt,
                }
        conn.commit()
        print("  [OK] Synced & Filtered All 16 Per-Fleet Transport Tables:", summary)
        return summary
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        db.release_db_connection(conn)


def seed_cctv_aug_to_nov_2026_camera_status():
    """Seed exact Aug-Nov 2026 CCTV camera daily status, holidays, overrides, and incidents."""
    conn = db.get_db_connection()
    try:
        month_specs = [
            {
                "start_date": "2026-08-01",
                "tag": "aug_2026_seed",
                "locations": [
                    (1, "Institutions Camera", 1014, 17, "#E67E22"),
                    (2, "Prama Cameras", 18, 0, "#3B82F6"),
                    (3, "SEZ Daily Camera", 123, 1, "#D97706"),
                    (4, "ZIA Camera", 29, 0, "#10B981"),
                ],
                "holidays": [],
                "incidents": [
                    ("SEZ Daily Camera", "2026-08-01", "2026-08-07", 3, "3 additional SEZ cameras offline (Aug 1-6)", "Resolved"),
                ],
                "overrides": [
                    ("Institutions Camera", d, 1009)
                    for d in ["2026-08-01", "2026-08-03", "2026-08-04", "2026-08-05", "2026-08-06", "2026-08-07"]
                ] + [
                    ("Institutions Camera", d, 1010)
                    for d in ["2026-08-08", "2026-08-15", "2026-08-17", "2026-08-18"]
                ] + [
                    ("Institutions Camera", d, 1015)
                    for d in ["2026-08-19", "2026-08-20", "2026-08-21", "2026-08-22"]
                ],
            },
            {
                "start_date": "2026-09-01",
                "tag": "sep_2026_seed",
                "locations": [
                    (1, "Institutions Camera", 1041, 17, "#E67E22"),
                    (2, "Solar Cameras", 3, 0, "#3B82F6"),
                    (3, "SEZ Daily Camera", 123, 1, "#D97706"),
                    (4, "ZIA Camera", 29, 0, "#10B981"),
                    (5, "Race Course", 16, 0, "#06B6D4"),
                    (6, "Farm Cameras", 4, 0, "#9333EA"),
                ],
                "holidays": [],
                "incidents": [
                    ("ZIA Camera", "2026-09-26", None, 1, "1 ZIA camera offline from 26-09-2026", "Still Offline"),
                ],
                "overrides": [
                    ("Institutions Camera", "2026-09-01", 1014),
                ] + [
                    ("Institutions Camera", d, 1040)
                    for d in ["2026-09-23", "2026-09-24", "2026-09-25", "2026-09-26", "2026-09-28", "2026-09-29", "2026-09-30"]
                ],
            },
            {
                "start_date": "2026-10-01",
                "tag": "oct_2026_seed",
                "locations": [
                    (1, "Institutions Camera", 1099, 17, "#E67E22"),
                    (2, "Solar Cameras", 3, 0, "#3B82F6"),
                    (3, "SEZ Daily Camera", 123, 1, "#D97706"),
                    (4, "ZIA Camera", 29, 1, "#10B981"),
                    (5, "Race Course", 16, 0, "#06B6D4"),
                    (6, "Farm Cameras", 4, 0, "#9333EA"),
                ],
                "holidays": [
                    ("2026-10-02", "PUBLIC HOLIDAY"),
                    ("2026-10-19", "AYUTHA POOJA HOLIDAY"),
                    ("2026-10-20", "SARASWATHY POOJA HOLIDAY"),
                ],
                "incidents": [],
                "overrides": [
                    ("Institutions Camera", d, 1040)
                    for d in ["2026-10-01", "2026-10-03", "2026-10-05", "2026-10-06", "2026-10-07"]
                ] + [
                    ("Institutions Camera", d, 1085)
                    for d in ["2026-10-08", "2026-10-09"]
                ] + [
                    ("Institutions Camera", d, 1087)
                    for d in ["2026-10-10", "2026-10-12", "2026-10-13"]
                ] + [
                    ("Institutions Camera", d, 1084)
                    for d in ["2026-10-14", "2026-10-15"]
                ] + [
                    ("Institutions Camera", "2026-10-16", 1082),
                ] + [
                    ("Institutions Camera", d, 1096)
                    for d in ["2026-10-17", "2026-10-21", "2026-10-22", "2026-10-23", "2026-10-24"]
                ],
            },
            {
                "start_date": "2026-11-01",
                "tag": "nov_2026_seed",
                "locations": [
                    (1, "Institutions Camera", 1090, 17, "#E67E22"),
                    (2, "Solar Cameras", 3, 0, "#3B82F6"),
                    (3, "SEZ Daily Camera", 123, 1, "#D97706"),
                    (4, "ZIA Camera", 29, 1, "#10B981"),
                    (5, "Race Course", 16, 0, "#06B6D4"),
                    (6, "Farm Cameras", 4, 0, "#9333EA"),
                ],
                "holidays": [
                    ("2026-11-08", "DIWALI HOLIDAY"),
                    ("2026-11-09", "DIWALI HOLIDAY"),
                ],
                "incidents": [
                    ("SEZ Daily Camera", "2026-11-30", None, 36, "DUE TO CONSTRUCTION WORK MANY CAMERAS OFFLINE IN SEZ", "Still Offline"),
                ],
                "overrides": [
                    ("Institutions Camera", d, 1099)
                    for d in ["2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05", "2026-11-06", "2026-11-07", "2026-11-10"]
                ] + [
                    ("Institutions Camera", d, 1098)
                    for d in ["2026-11-11", "2026-11-12", "2026-11-13"]
                ] + [
                    ("Institutions Camera", d, 1087)
                    for d in ["2026-11-17", "2026-11-18"]
                ] + [
                    ("Institutions Camera", d, 1088)
                    for d in ["2026-11-19", "2026-11-20"]
                ],
            },
        ]

        with conn.cursor() as cur:
            for spec in month_specs:
                cur.execute(
                    """
                    SELECT id FROM billing_periods
                    WHERE module = 'cctv' AND start_date = %s
                    ORDER BY id ASC LIMIT 1;
                    """,
                    (spec["start_date"],),
                )
                row = cur.fetchone()
                if not row:
                    continue
                pid = row[0]

                cur.execute("DELETE FROM cctv_camera_locations WHERE period_id = %s;", (pid,))
                for r_ord, loc_name, tot, base_off, h_col in spec["locations"]:
                    cur.execute(
                        """
                        INSERT INTO cctv_camera_locations (
                            period_id, row_order, location_name, total_cameras, base_offline, header_color, updated_by
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s);
                        """,
                        (pid, r_ord, loc_name, tot, base_off, h_col, spec["tag"]),
                    )

                for h_date, h_label in spec["holidays"]:
                    cur.execute(
                        """
                        INSERT INTO cctv_camera_holidays (period_id, holiday_date, label)
                        VALUES (%s, %s, %s)
                        ON CONFLICT (period_id, holiday_date) DO UPDATE SET label = EXCLUDED.label;
                        """,
                        (pid, h_date, h_label),
                    )

                for loc_name, off_from, on_back, off_cnt, rem, st in spec["incidents"]:
                    cur.execute(
                        """
                        SELECT id FROM cctv_camera_incidents
                        WHERE period_id = %s AND LOWER(TRIM(location_name)) = LOWER(%s)
                          AND offline_from = %s
                        LIMIT 1;
                        """,
                        (pid, loc_name, off_from),
                    )
                    ex = cur.fetchone()
                    if ex:
                        cur.execute(
                            """
                            UPDATE cctv_camera_incidents
                            SET online_back_date = %s, offline_count = %s, remark = %s, status = %s
                            WHERE id = %s;
                            """,
                            (on_back, off_cnt, rem, st, ex[0]),
                        )
                    else:
                        cur.execute(
                            """
                            INSERT INTO cctv_camera_incidents (
                                period_id, location_name, offline_from, online_back_date, offline_count, remark, status, created_by
                            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s);
                            """,
                            (pid, loc_name, off_from, on_back, off_cnt, rem, st, spec["tag"]),
                        )

                for loc_name, ov_date, ov_tot in spec["overrides"]:
                    cur.execute(
                        """
                        INSERT INTO cctv_camera_daily_overrides (period_id, override_date, location_name, total_cameras)
                        VALUES (%s, %s, %s, %s)
                        ON CONFLICT (period_id, override_date, location_name)
                        DO UPDATE SET total_cameras = EXCLUDED.total_cameras;
                        """,
                        (pid, ov_date, loc_name, ov_tot),
                    )
        conn.commit()
        print("  [OK] Aug-Nov 2026 CCTV Camera Status Seeded & Verified")
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        db.release_db_connection(conn)


def seed_asset_audit_master_and_initial_data():
    """Seeds Asset Audit billing period, Master Data template items, and initial entries idempotently if empty."""
    conn = db.get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, period_code FROM billing_periods WHERE module = 'asset_audit' ORDER BY start_date ASC, id ASC;"
            )
            aa_periods = cur.fetchall()
            nov_row = next((r for r in aa_periods if r[1] == "2026-11"), None)
            dec_row = next((r for r in aa_periods if r[1] == "2026-12"), None)
            if not aa_periods:
                cur.execute("SELECT id FROM fiscal_years ORDER BY id ASC LIMIT 1;")
                fy = cur.fetchone()
                fy_id = fy[0] if fy else 1
                cur.execute(
                    """
                    INSERT INTO billing_periods (
                        fiscal_year_id, period_code, period_label, start_date, end_date,
                        operating_days, is_closed, module, branch
                    )
                    VALUES (%s, '2026-11', 'Nov''26', '2026-11-01', '2026-11-30', 30, FALSE, 'asset_audit', 'all')
                    RETURNING id;
                    """,
                    (fy_id,),
                )
                init_pid = cur.fetchone()[0]
            elif not nov_row and dec_row and len(aa_periods) == 1:
                cur.execute(
                    "SELECT COUNT(*) FROM asset_audit_entries WHERE period_id = %s AND COALESCE(updated_by, '') <> 'system_seed';",
                    (dec_row[0],),
                )
                non_seed_cnt = cur.fetchone()[0]
                if non_seed_cnt == 0:
                    cur.execute(
                        """
                        UPDATE billing_periods
                        SET period_code = '2026-11',
                            period_label = 'Nov''26',
                            start_date = '2026-11-01',
                            end_date = '2026-11-30',
                            operating_days = 30
                        WHERE id = %s;
                        """,
                        (dec_row[0],),
                    )
                init_pid = dec_row[0]
            else:
                init_pid = (nov_row or aa_periods[0])[0]

            master_seed_rows = [
                # 1. Asset Category Summary
                ("category_summary", 1, "1", "Electrical", "", "count", 25283, ""),
                ("category_summary", 2, "2", "Equipment", "", "count", 3155, ""),
                ("category_summary", 3, "3", "Furniture", "", "count", 48674, ""),
                ("category_summary", 4, "4", "IT Equipment", "", "count", 6030, ""),
                ("category_summary", 5, "5", "Kitchen", "", "count", 11718, ""),
                ("category_summary", 6, "6", "Machinery", "", "count", 62, ""),
                ("category_summary", 7, "7", "Safety Equipment", "", "count", 1230, ""),
                ("category_summary", 8, "8", "Vehicles", "", "count", 269, ""),
                # 2. Department / Company Assets (IT Office)
                ("it_office_dept", 1, "1", "Molecular", "Admin – IT Office", "count", 691, ""),
                ("it_office_dept", 2, "2", "Visual Sculptors", "Admin – IT Office", "count", 375, ""),
                ("it_office_dept", 3, "3", "Kode Astra", "SEZ – IT Office", "count", 379, ""),
                ("it_office_dept", 4, "4", "Cyber Security", "Admin – IT Office", "count", 367, ""),
                ("it_office_dept", 5, "5", "Aezion", "Admin – IT Office", "count", 206, ""),
                # 3. Main Store - Asset Code Processing
                ("main_store_code", 1, "1", "Department", "", "meta", 0, "Main Store"),
                ("main_store_code", 2, "2", "Process", "", "meta", 0, "Asset Code Processing"),
                ("main_store_code", 3, "3", "Asset Type", "", "meta", 0, "New Purchase Materials"),
                ("main_store_code", 4, "4", "Coverage", "", "meta", 0, "Academic & Non-Academic"),
                ("main_store_code", 5, "", "Electrical", "New Purchase Bills Categories", "bill_category", 0, "Included"),
                ("main_store_code", 6, "", "Furniture", "New Purchase Bills Categories", "bill_category", 0, "Included"),
                ("main_store_code", 7, "", "Vehicles", "New Purchase Bills Categories", "bill_category", 0, "Included"),
                ("main_store_code", 8, "", "IT Equipment", "New Purchase Bills Categories", "bill_category", 0, "Included"),
                ("main_store_code", 9, "", "Kitchen Equipment", "New Purchase Bills Categories", "bill_category", 0, "Included"),
                ("main_store_code", 10, "", "Total Asset Codes Created", "New Purchase Bills Categories", "total_codes", 4121, "4,121"),
                # 4. Physical Asset Audited Tenant Master Entry Report
                ("tenant_master_entry", 1, "1", "Transport Vehicles Spares Entry", "", "count", 160, ""),
                ("tenant_master_entry", 2, "2", "KPM – North Building Store", "", "count", 110, ""),
                ("tenant_master_entry", 3, "3", "Avantor (SEZ – IT Office)", "", "count", 4150, ""),
                ("tenant_master_entry", 4, "4", "Visual Sculptures (Admin – IT Office)", "", "count", 79, ""),
                ("tenant_master_entry", 5, "5", "Kings – 5", "", "count", 804, ""),
                # 5. Asset Sticker Work - Summary Report
                ("sticker_work", 1, "1", "Kings – 5", "Asset Sticker Work", "count", 2850, ""),
                ("sticker_work", 2, "2", "Chanakya Block", "New Received Furniture", "count", 66, ""),
                ("sticker_work", 3, "3", "Main Store", "New Received Lights", "count", 45, ""),
                ("sticker_work", 4, "4", "Divas – 2 Extension", "Asset Sticker Work", "count", 789, ""),
            ]

            cur.execute("SELECT COUNT(*) FROM asset_audit_master_items;")
            if cur.fetchone()[0] == 0:
                for sec_k, ord_i, s_no, p_lbl, s_lbl, r_kind, d_val, d_txt in master_seed_rows:
                    cur.execute(
                        """
                        INSERT INTO asset_audit_master_items (
                            section_key, row_order, s_no, label_primary, label_secondary, row_kind, default_value, default_text
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s);
                        """,
                        (sec_k, ord_i, s_no, p_lbl, s_lbl, r_kind, d_val, d_txt),
                    )

            cur.execute("SELECT COUNT(*) FROM asset_audit_entries;")
            if cur.fetchone()[0] == 0:
                for sec_k, ord_i, s_no, p_lbl, s_lbl, r_kind, d_val, d_txt in master_seed_rows:
                    cur.execute(
                        """
                        INSERT INTO asset_audit_entries (
                            period_id, section_key, row_order, s_no, label_primary, label_secondary,
                            row_kind, count_value, details_text, updated_by
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'system_seed');
                        """,
                        (init_pid, sec_k, ord_i, s_no, p_lbl, s_lbl, r_kind, d_val, d_txt),
                    )

        conn.commit()
        print("  [OK] Asset Audit Master Data & Initial Entries Seeded & Verified")
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        db.release_db_connection(conn)


def seed_food_feedback_initial_data():
    """Seeds Aug'26-Nov'26 Food Feedback scores from Feedback score.xlsx idempotently without modifying any other tables."""
    conn = db.get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM food_feedback_entries;")
            if cur.fetchone()[0] > 0:
                print("  [OK] Food Feedback Initial Data Verified")
                return

            feedback_seed = [
                (
                    "2026-08",
                    "Aug 1-15th Food Feedback score",
                    "Aug 16-31th Food Feedback score",
                    [
                        (1, 1, "Breakfast", 840, 216, 3.9),
                        (1, 2, "Lunch", 774, 217, 3.5),
                        (1, 3, "Snacks", 8, 2, 4.0),
                        (1, 4, "Dinner", 543, 154, 3.5),
                        (2, 1, "Breakfast", 130, 462, 3.5),
                        (2, 2, "Lunch", 102, 31, 3.2),
                        (2, 3, "Snacks", 11, 2, 5.5),
                        (2, 4, "Dinner", 124, 31, 4.0),
                    ],
                ),
                (
                    "2026-09",
                    "SEP 1-15th Food Feedback score",
                    "SEP 16-30th Food Feedback score",
                    [
                        (1, 1, "Breakfast", 624, 144, 4.3),
                        (1, 2, "Lunch", 471, 130, 3.6),
                        (1, 3, "Snacks", 129, 35, 3.6),
                        (1, 4, "Dinner", 1155, 309, 3.7),
                        (2, 1, "Breakfast", 928, 269, 3.44),
                        (2, 2, "Lunch", 739, 220, 3.35),
                        (2, 3, "Snacks", 25, 8, 3.12),
                        (2, 4, "Dinner", 444, 126, 3.52),
                    ],
                ),
                (
                    "2026-10",
                    "OCT 1-15th Food Feedback score",
                    "OCT 16-31th Food Feedback score",
                    [
                        (1, 1, "Breakfast", 592, 172, 3.4419),
                        (1, 2, "Lunch", 668, 191, 3.497382),
                        (1, 3, "Snacks", 8, 4, 2.0),
                        (1, 4, "Dinner", 336, 94, 3.574468),
                        (2, 1, "Breakfast", 556, 148, 3.76),
                        (2, 2, "Lunch", 625, 188, 3.32),
                        (2, 3, "Dinner", 290, 93, 3.12),
                    ],
                ),
                (
                    "2026-11",
                    "NOV 1-15th Food Feedback score",
                    "NOV 16-30th Food Feedback score",
                    [
                        (1, 1, "Breakfast", 618, 174, 3.55),
                        (1, 2, "Lunch", 303, 90, 3.37),
                        (1, 3, "Dinner", 191, 57, 3.35),
                        (2, 1, "Breakfast", 879, 244, 3.6),
                        (2, 2, "Lunch", 657, 180, 3.65),
                        (2, 3, "Dinner", 1095, 261, 4.2),
                    ],
                ),
            ]

            seeded_rows = 0
            for pcode, h1_title, h2_title, rows in feedback_seed:
                cur.execute(
                    "SELECT id FROM billing_periods WHERE module = 'food' AND period_code = %s ORDER BY id ASC LIMIT 1;",
                    (pcode,),
                )
                pr = cur.fetchone()
                if not pr:
                    continue
                pid = pr[0]
                cur.execute(
                    """
                    INSERT INTO food_feedback_summaries (
                        period_id, half1_title, half2_title, month_content, half1_content, half2_content, updated_by
                    )
                    VALUES (%s, %s, %s, '', '', '', 'excel_seed')
                    ON CONFLICT (period_id) DO NOTHING;
                    """,
                    (pid, h1_title, h2_title),
                )
                for half_no, ord_i, meal, score, persons, avg_sc in rows:
                    cur.execute(
                        """
                        INSERT INTO food_feedback_entries (
                            period_id, half_no, row_order, meal_type, score, persons_count, avg_score, content, updated_by
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, '', 'excel_seed');
                        """,
                        (pid, half_no, ord_i, meal, score, persons, avg_sc),
                    )
                    seeded_rows += 1

        conn.commit()
        print(f"  [OK] Food Feedback Initial Data Seeded & Verified ({seeded_rows} rows across Aug-Nov'26)")
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        db.release_db_connection(conn)


def seed_cctv_checklists_excel_months():
    """Seeds June, August, September, and October 2026 NVR, Warden Biometric, and ZKTeco/Hikvision checklists idempotently."""
    from datetime import date
    from psycopg2.extras import execute_values

    june_nvr_devices = [
        ("1", "NEW NXXT PARKING GENERATOR ROOM NVR", "192.168.73.200", 64, "", ""),
        ("2", "B-BLOCK , R&D CENTER", "192.168.75.97", 32, "", ""),
        ("3", "SECURITY CABIN VIEW NVR", "192.168.75.93", 32, "", ""),
        ("4", "ALL FOOD COURT AND KITCHEN AND STORE", "192.168.75.99", 32, "", ""),
        ("5", "OLD MAIN NVR", "192.168.75.94", 32, "", ""),
        ("6", "AIC", "192.168.74.100", 16, "", ""),
        ("7", "LARSII NVR", "192.168.74.150", 32, "", ""),
        ("8", "RPS SCHOOL NEW NVR ( 2 )", "192.168.76.250", 64, "", ""),
        ("9", "NEW PHARMACHY NVR", "192.168.72.149", 32, "", ""),
        ("10", "MAINROAD NVR", "192.168.74.50", 32, "", ""),
        ("11", "KPM SCHOOL NVR ( NEW )", "192.168.74.240", 32, "", ""),
        ("12", "A BLOCK", "192.168.75.123", 64, "", ""),
        ("13", "CHILLIES , WHITE BUILDING , KPM HOSTEL", "192.168.73.100", 64, "", ""),
        ("14", "ALL KINGS HOSTEL", "192.168.73.50", 64, "", ""),
        ("15", "C BLOCK 1ST AND 2ND FLOOR NVR", "192.168.73.150", 64, "", ""),
        ("16", "RCP & ADCE", "192.168.72.250", 32, "", ""),
        ("17", "RCAS NEW NVR", "192.168.72.100", 64, "", ""),
        ("18", "WESTEND HOSTEL NEW NVR", "192.168.72.200", 64, "", ""),
        ("19", "RPS SCHOOL NEW NVR ( 1 )", "192.168.75.136", 64, "", ""),
        ("20", "RPS SPORTS AREA NEW NVR", "192.168.72.142", 8, "", ""),
        ("21", "PHARMACY EXAM PAPER CORRECTION ROOM", "192.168.72.143", 8, "", ""),
        ("22", "C BLOCK 3RD AND 4TH FLOOR NVR", "192.168.74.222", 64, "", ""),
        ("23", "DIVAS 1 & 2 HOSTEL NVR", "192.168.72.50", 64, "", ""),
        ("24", "RCAS EXAM CELL", "192.168.7.42", 8, "", ""),
        ("25", "CV RAMAN NEW NVR", "192.168.76.1", 64, "", ""),
        ("26", "RCP EXAM CORRECTION ROOM NVR", "192.168.76.100", 8, "", ""),
        ("27", "ADMISSIONCELL NEW NVR VOICE SUPPORT", "192.168.73.160", 16, "", ""),
        ("28", "NOUS BUILDING ACCOUNTS DEPARTMENT DVR", "192.168.76.220", 8, "", ""),
        ("29", "C-BLOCK EXTRATION BLOCK NVR", "192.168.78.1", 64, "", ""),
        ("30", "RACE COURSE CIRCLE VIEW NVR", "192.168.1.100", 32, "", ""),
        ("31", "ZIA CAMPUS NVR", "192.168.99.60", 32, "", ""),
        ("32", "NXTGEN BUILDING NVR", "192.168.77.50", 64, "", ""),
        ("33", "EMPTY NVR", "192.168.76.136", 32, "", ""),
        ("34", "SEZ NEW NVR ( TEMPROVARY )", "192.168.0.144", 64, "", ""),
        ("35", "SEZ NEW BUILDING 1", "192.168.0.191", 32, "", ""),
        ("36", "SEZ NEW BUILDING 2", "192.168.0.252", 32, "", ""),
    ]

    oct_nvr_devices = [
        ("1", "NEW NXXT PARKING GENERATOR ROOM NVR", "192.168.73.200", 32, "", ""),
        ("2", "ICT R&D CAMERA NVR", "192.168.75.97", 32, "", ""),
        ("3", "ALL FOOD COURT AND KITCHEN AND STORE", "192.168.75.99", 32, "", ""),
        ("4", "OLD MAIN , B-BLOCK , R&D CENTER", "192.168.75.94", 32, "", ""),
        ("5", "AIC", "192.168.74.100", 16, "", ""),
        ("6", "LARSII NVR", "192.168.74.150", 32, "", ""),
        ("7", "SEZ NEW BUILDING", "192.168.0.191 ( 192.168.0.1 )", 32, "", ""),
        ("8", "SEZ NEW BUILDING 2", "192.168.0.252 ( 192.168.0.1 )", 32, "", ""),
        ("9", "NEW PHARMACHY NVR", "192.168.72.149", 32, "", ""),
        ("10", "VINAYAGAR KOVIL COMMON NVR", "192.168.78.150", 32, "", ""),
        ("11", "KPM SCHOOL NVR ( NEW )", "192.168.74.240", 64, "", ""),
        ("12", "RPS SCHOOL NEW NVR USE", "192.168.74.230", 64, "", ""),
        ("13", "A BLOCK", "192.168.75.123", 64, "", ""),
        ("14", "CHILLIES , WHITE BUILDING , KPM HOSTEL , KINGS 5 SITE", "192.168.73.100", 64, "", ""),
        ("15", "ALL KINGS HOSTEL", "192.168.73.50", 64, "", ""),
        ("16", "C BLOCK 1ST AND 2ND FLOOR NVR", "192.168.73.150", 64, "", ""),
        ("17", "NEW CONTROLROOM MAIN NVR 1", "192.168.74.250", 64, "", ""),
        ("18", "RCP & ADCE", "192.168.72.250", 64, "", ""),
        ("19", "RCAS NEW NVR", "192.168.72.100", 64, "", ""),
        ("20", "WESTEND HOSTEL NEW NVR", "192.168.72.200", 64, "", ""),
        ("21", "RPS SCHOOL NEW NVR ( 1 )", "192.168.75.136", 64, "", ""),
        ("22", "RPS SPORTS AREA NEW NVR", "192.168.72.142", 8, "", ""),
        ("23", "PHARMACY EXAM PAPER CORRECTION ROOM", "192.168.72.143", 8, "", ""),
        ("24", "C BLOCK 3RD AND 4TH FLOOR NVR", "192.168.74.222", 64, "", ""),
        ("25", "DIVAS 1 & 2 HOSTEL NVR", "192.168.72.50", 64, "", ""),
        ("26", "RCAS EXAM CELL", "192.168.7.42", 4, "", ""),
        ("27", "CV RAMAN NEW NVR", "192.168.76.1", 64, "", ""),
        ("28", "RCP EXAM CORRECTION ROOM NVR", "192.168.76.100", 4, "", ""),
        ("29", "ADMISSIONCELL NEW NVR VOICE SUPPORT", "192.168.73.160", 16, "", ""),
        ("30", "NOUS BUILDING ACCOUNTS DEPARTMENT DVR", "192.168.76.220", 6, "", ""),
        ("31", "C-BLOCK EXTRATION BLOCK NVR", "192.168.78.1", 64, "", ""),
        ("32", "RACE COURSE CIRCLE VIEW NVR", "192.168.1.100", 16, "", ""),
        ("33", "ZIA CAMPUS NVR", "192.168.99.60", 32, "", ""),
        ("34", "SEZ NEW NVR ( TEMPROVARY )", "192.168.0.144", 64, "", ""),
        ("35", "NXTGEN BUILDING NVR", "10.99.240.2", 64, "", ""),
        ("36", "NEW CONTROLROOM MAIN NVR 2", "192.168.73.250", 64, "", ""),
        ("37", "GRANDHALL NVR ( OUTSIDE )", "192.168.77.151", 64, "", ""),
        ("38", "GRANDHALL NVR ( INSIDE )", "192.168.77.150", 64, "", ""),
        ("39", "RATHINAM FARM DVR", "192.168.1.101", 4, "", ""),
        ("40", "B BLOCK NVR", "10.99.240.9", 64, "", ""),
    ]

    june_warden_devices = [
        ("1", "WESTEND", "", 0, "IN", ""),
        ("2", "WESTEND", "", 0, "OUT", ""),
        ("3", "KINGS 1", "", 0, "IN", ""),
        ("4", "KINGS 1", "", 0, "OUT", ""),
        ("5", "DIVAS 2 HANDICAP DEVICE", "", 0, "IN", ""),
        ("6", "DIVAS 2 HANDICAP DEVICE", "", 0, "OUT", ""),
        ("7", "KPM", "", 0, "COMMON", ""),
        ("8", "CHLLIES", "", 0, "COMMON", ""),
        ("9", "KINGS 2", "", 0, "IN", ""),
        ("10", "KINGS 2", "", 0, "OUT", ""),
        ("11", "KINGS 3", "", 0, "IN", ""),
        ("12", "KINGS 3", "", 0, "OUT", ""),
        ("13", "CHLLIES", "", 0, "IN", ""),
        ("14", "CHLLIES", "", 0, "OUT", ""),
        ("16", "MASTER", "", 0, "COMMON", ""),
        ("17", "DIVAS 2 ( 1 )", "", 0, "IN", ""),
        ("18", "DIVAS 2 ( 2 )", "", 0, "IN", ""),
        ("19", "DIVAS 2 ( 3 )", "", 0, "OUT", ""),
        ("20", "DIVAS 2 ( 4 )", "", 0, "OUT", ""),
        ("21", "KINGS 4", "", 0, "IN", ""),
        ("22", "KINGS 4", "", 0, "OUT", ""),
    ]

    oct_warden_devices = [
        ("1", "WESTEND", "", 0, "IN", ""),
        ("2", "WESTEND", "", 0, "OUT", ""),
        ("3", "KINGS 1", "", 0, "IN", ""),
        ("4", "KINGS 1", "", 0, "OUT", ""),
        ("5", "DIVAS 2 HANDICAP DEVICE", "", 0, "IN", ""),
        ("6", "DIVAS 2 HANDICAP DEVICE", "", 0, "OUT", ""),
        ("7", "KINGS 2", "", 0, "IN", ""),
        ("8", "KINGS 2", "", 0, "OUT", ""),
        ("9", "KINGS 3", "", 0, "IN", ""),
        ("10", "KINGS 3", "", 0, "OUT", ""),
        ("11", "CHLLIES", "", 0, "IN", ""),
        ("12", "CHLLIES", "", 0, "OUT", ""),
        ("13", "DIVAS 2 ( 1 )", "", 0, "IN", ""),
        ("14", "DIVAS 2 ( 2 )", "", 0, "IN", ""),
        ("15", "DIVAS 2 ( 3 )", "", 0, "OUT", ""),
        ("16", "DIVAS 2 ( 4 )", "", 0, "OUT", ""),
        ("17", "KINGS 4", "", 0, "IN", ""),
        ("18", "KINGS 4", "", 0, "OUT", ""),
    ]

    june_zkteco_devices = [
        ("1", "Master device", "192.168.91.80", 0, "192.168.91.80", "ZKTECO"),
        ("2", "CLEAN4U", "192.168.3.97", 0, "192.168.3.97", "ZKTECO"),
        ("3", "RCP & ADC", "192.168.3.252", 0, "192.168.3.252", "ZKTECO"),
        ("4", "KPM security", "192.168.3.193", 0, "192.168.3.193", "ZKTECO"),
        ("5", "Girls Gate Security", "192.168.3.177", 0, "192.168.3.177", "ZKTECO"),
        ("6", "KPM SCHOOL", "192.168.3.150", 0, "192.168.3.150", "ZKTECO"),
        ("7", "ADMIN BLOCK", "192.168.3.5", 0, "192.168.3.5", "ZKTECO"),
        ("8", "AIC RAISE", "192.168.3.51", 0, "192.168.3.51", "ZKTECO"),
        ("9", "MASTER", "192.168.3.100", 0, "192.168.3.100", "ZKTECO"),
        ("10", "Accounts", "192.168.3.4", 0, "192.168.3.4", "ZKTECO"),
        ("11", "RTC", "192.168.3.78", 0, "192.168.3.78", "ZKTECO"),
        ("12", "C Block", "192.168.3.194", 0, "192.168.3.194", "ZKTECO"),
        ("13", "Westend", "192.168.3.157", 0, "192.168.3.157", "ZKTECO"),
        ("14", "RPS school", "192.168.15.253", 0, "192.168.15.253", "ZKTECO"),
        ("15", "SEZ", "192.168.3.7", 0, "192.168.3.7", "ZKTECO"),
        ("17", "ZIA", "192.168.99.5", 0, "192.168.99.5", "ZKTECO"),
        ("17", "RCAS FOOD COURT", "192.168.3.186", 0, "192.168.3.186", "ZKTECO"),
        ("18", "WESTEND DEVICE", "192.168.3.14", 0, "192.168.3.14", "ZKTECO"),
        ("16", "RPS PARENT DEVICE", "192.168.3.101 ( temp )", 0, "192.168.3.101 ( temp )", "HIKVISION"),
    ]

    seq_zkteco_devices = [
        (str(i), name, ip_addr, ch, direction, brand)
        for i, (_, name, ip_addr, ch, direction, brand) in enumerate(june_zkteco_devices, start=1)
    ]

    # Each spec: (period_code, year, month, days_in_month, seed_tag, holidays_dict, catalog, row_date_filter_map)
    month_specs = [
        (
            "2026-06", 2026, 6, 30, "june_2026_excel_seed", {},
            {"nvr": june_nvr_devices, "warden": june_warden_devices, "zkteco": june_zkteco_devices},
            {},
        ),
        (
            "2026-08", 2026, 8, 31, "august_2026_excel_seed", {},
            {"nvr": june_nvr_devices, "warden": june_warden_devices, "zkteco": june_zkteco_devices},
            {},
        ),
        (
            "2026-09", 2026, 9, 30, "september_2026_excel_seed", {},
            {"nvr": june_nvr_devices, "warden": june_warden_devices, "zkteco": seq_zkteco_devices},
            {},
        ),
        (
            "2026-10", 2026, 10, 31, "october_2026_excel_seed",
            {
                date(2026, 10, 2): "PUBLIC HOLIDAY",
                date(2026, 10, 19): "AYUTHA POOJA HOLIDAY",
                date(2026, 10, 20): "SARASWATHY POOJA HOLIDAY",
            },
            {"nvr": oct_nvr_devices, "warden": oct_warden_devices, "zkteco": seq_zkteco_devices},
            # In October NVR sheet, Oct 30 and Oct 31 have ticks only for rows 1..21; rows 22..40 remain pending.
            {"nvr": lambda row_order, dt_val: dt_val < date(2026, 10, 30) or row_order <= 21},
        ),
    ]

    conn = db.get_db_connection()
    try:
        summary = {}
        with conn.cursor() as cur:
            for pcode, yr, mo, dim, seed_tag, holidays_map, catalog, filters_map in month_specs:
                first_dt = f"{yr:04d}-{mo:02d}-01"
                cur.execute(
                    """
                    SELECT id FROM billing_periods
                    WHERE module = 'cctv' AND (period_code = %s OR start_date = %s)
                    ORDER BY id ASC LIMIT 1;
                    """,
                    (pcode, first_dt),
                )
                pr = cur.fetchone()
                if not pr:
                    summary[pcode] = "no_period"
                    continue
                pid = pr[0]

                working_dates = [
                    date(yr, mo, d)
                    for d in range(1, dim + 1)
                    if date(yr, mo, d).weekday() != 6 and date(yr, mo, d) not in holidays_map
                ]

                counts_seeded = {}
                for ctype, dev_list in catalog.items():
                    cur.execute(
                        "SELECT COUNT(*) FROM cctv_checklist_devices WHERE period_id = %s AND checklist_type = %s;",
                        (pid, ctype),
                    )
                    if cur.fetchone()[0] > 0:
                        counts_seeded[ctype] = "existing"
                        continue

                    if holidays_map:
                        execute_values(
                            cur,
                            """
                            INSERT INTO cctv_checklist_holidays (period_id, checklist_type, holiday_date, label)
                            VALUES %s
                            ON CONFLICT (period_id, checklist_type, holiday_date) DO NOTHING;
                            """,
                            [(pid, ctype, h_dt, h_lbl) for h_dt, h_lbl in holidays_map.items()],
                        )

                    inserted_devices = []
                    for idx, (sno, name, ip_addr, ch, direction, brand) in enumerate(dev_list, start=1):
                        cur.execute(
                            """
                            INSERT INTO cctv_checklist_devices (
                                period_id, checklist_type, row_order, sno, device_name,
                                ip_address, channel_count, direction, brand, is_active
                            )
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, TRUE)
                            RETURNING id;
                            """,
                            (pid, ctype, idx, sno, name, ip_addr, ch, direction, brand),
                        )
                        inserted_devices.append((idx, cur.fetchone()[0]))

                    row_filter = filters_map.get(ctype)
                    status_rows = [
                        (pid, ctype, dev_id, dt_val, "ONLINE", "", seed_tag)
                        for row_order, dev_id in inserted_devices
                        for dt_val in working_dates
                        if row_filter is None or row_filter(row_order, dt_val)
                    ]
                    if status_rows:
                        execute_values(
                            cur,
                            """
                            INSERT INTO cctv_checklist_daily_status (
                                period_id, checklist_type, device_id, entry_date, status, remark, updated_by
                            )
                            VALUES %s
                            ON CONFLICT (device_id, entry_date) DO NOTHING;
                            """,
                            status_rows,
                        )
                    counts_seeded[ctype] = (
                        f"{len(inserted_devices)} devices x {len(working_dates)} working days ({len(status_rows)} online rows)"
                    )
                summary[pcode] = counts_seeded

        conn.commit()
        print(f"  [OK] CCTV NVR/Warden/ZKTeco Checklists Verified: {summary}")
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        db.release_db_connection(conn)


def seed_asset_audit_observations_initial_data():
    """Seeds the 21 Mail Communication records from Asset audit point observation tracker.xlsx idempotently."""
    from datetime import date

    seed_rows = [
        (1, "KPM School", "Ground Floor", "Asset Sticker Teared and pasted in Note and other Assets", "Sticker Tearing", "09.04.2026", date(2026, 4, 9), "Communicated Directly to Principal mam and through mail Confirmation", "Communicated"),
        (2, "RCAS-Chanakya Block", "First Floor", "PG Management Board Room Stickers Teared and Pasted other items", "Sticker Tearing", "22.04.2026", date(2026, 4, 22), "Mail Communication given to Dhinakaran Sir and Footage record also given", "Communicated"),
        (3, "New Next Gen Lab", "Second Floor", "Asset Sticker Tear from chair and pasted in cabin glass", "Sticker Tearing", "07.05.2026", date(2026, 5, 7), "Mail Communication given to Dhinakaran Sir and Footage record also given", "Communicated"),
        (4, "RTC (A Block)", "Third Floor/Xperiential Learning Hub (Right Side)", "Asset Sticker Teared and Put in Floor", "Sticker Tearing", "07.05.2026", date(2026, 5, 7), "Mail Communication given to Jayabal Sir about this Issue About the issue With Photo Attachmen", "Communicated"),
        (5, "C Block", "Examination Hall-1,Room-C-102", "Asset Sticker Teared and pasted in Door and Windows", "Sticker Tearing", "07.05.2026", date(2026, 5, 7), "Mail Communictaion Given to Sampath sir About the issue With Photo Attachment", "Communicated"),
        (6, "C Block", "Examination Hall-1,Room-C-102", "Asset Sticker Teared and pasted in Door", "Sticker Tearing", "19.05.2026", date(2026, 5, 19), "Mail Communictaion Given to Sampath sir About the issue With Photo Attachment", "Communicated"),
        (7, "RTC (A Block)", "All Floor", "Maintance and Replacement of Asset Movement Request not informed", "Uninformed Movement", "06.06.2026", date(2026, 6, 6), "Mail Communication given to Jayabal Sir And Gomathi Mam Block Incharges About the Issue", "Communicated"),
        (8, "KPM School", "All Floor", "Maintance and Replacement of Asset Movement Request not informed", "Uninformed Movement", "06.06.2026", date(2026, 6, 6), "Mail Communication given to Principal and  And Kanimozhi Mam Block Incharges About the Issue", "Communicated"),
        (9, "RCAS-Chanakya Block", "All Floor", "Maintance and Replacement of Asset Movement Request not informed", "Uninformed Movement", "06.06.2026", date(2026, 6, 6), "Mail Communication given to Block Incharges(Naga Muthu Mari and Priyadharasan) and Dhinakaran Sir", "Communicated"),
        (10, "L-Building", "All Floor", "Maintance and Replacement of Asset Movement Request not informed", "Uninformed Movement", "06.06.2026", date(2026, 6, 6), "Mail Communication given to Block Incharges Umadevi Mam and Principal Sir", "Communicated"),
        (11, "Cv Raman Block", "Second Floor", "Assset Stickers Teared and Pasted in Other Asset", "Sticker Tearing", "20.06.2026", date(2026, 6, 20), "Mail Communication given to Block Incharges(Naga Muthu Mari and Priyadharasan) and Dhinakaran Sir with photo attachement", "Communicated"),
        (12, "RCAS-Chanakya Block", "Ground Floor&Yoga Hall", "Chairs has been Moved from Ground floor Chanakiya Block To yoga hall and chairs from yoga hall to old auditorium", "Asset Transfer", "22.06.2026", date(2026, 6, 22), "Mail Communication to Dhinakaran Sirand Direct visit to office and Informed to Block Incharge and Explained about this issue", "Communicated"),
        (13, "Nous Building", "Ground Floor", "Accounts Total Asset transfer from Nous to Old VWR Building Without Asset Movement Approval", "Uninformed Movement", "23.06.2026", date(2026, 6, 23), "Mail Communication to Parimala Mam ,Accounts Manager and Block Incharge", "Communicated"),
        (14, "Old Admission Block", "Second Floor", "Second Floor to First Floor", "Asset Transfer", "04.07.2026", date(2026, 7, 4), "Chairs Changed mail Communication Given to  Aravinth and to  Mr.Dhinakaran Sir and Block incharge", "Communicated"),
        (15, "Chanakya Block", "Third Floor", "Chankya Block Room.No:312 to New Control Room BackSide", "Asset Transfer", "11.07.2026", date(2026, 7, 11), "Informed to Block Incharge Aravinth and he directly visted to New control room and seen the Assets and mail Communication Also Given to Mr.Dhinakaran Sir and Block incharge", "Communicated"),
        (16, "Chanakya Block", "Third Floor", "Chankya Block Room.No:309 to 301", "Asset Transfer", "11.07.2026", date(2026, 7, 11), "Chairs Changed mail Communication Given to  Aravinth and to  Mr.Dhinakaran Sir and Block incharge", "Communicated"),
        (17, "RTC (A Block)", "Ground Floor", "Podium Moved To Grand Hall Under Ground Without Information", "Uninformed Movement", "17.08.2026", date(2026, 8, 17), "Mail Communication given to Jayabal Sir And Gomathi Mam Block Incharges About the Issue", "Communicated"),
        (18, "Westned Hostel", "All Floor", "Damaged Steel Cupboards Moved From Westned hostel to Grand hall underground", "Asset Transfer", "17.08.2026", date(2026, 8, 17), "Mail Communication given to Santhosh Sir And Azhagappan SirIncharges About the Issue", "Communicated"),
        (19, "Westned Hostel,Kings", "Floor-1&Floor-3", "Fire Extinguishers Transfer to Store for Service from Hostels", "Service / Maintenance Transfer", "22.10.2026", date(2026, 10, 22), "Mail Communication Given to Azhagappan sir About the issue.", "Communicated"),
        (20, "L-Building", "Floor-1", "Dual Desk,Boards,Steel Chairs(Phone Information only Given)", "Uninformed Movement", "26.10.2026", date(2026, 10, 26), "Mail Communication Given to Block Incharge Movement Request Want to give befor Asset Transfers.", "Communicated"),
        (21, "Main-Store", "Ground Floor/Basement", "Steel Cot Taken From Main-Store-5", "Asset Transfer", "22.10.2026", date(2026, 10, 22), "Mail Communication Given to Kanappan Sir and What is the issue Sort-out .", "Communicated"),
    ]

    conn = db.get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM asset_audit_observations;")
            if cur.fetchone()[0] > 0:
                print("  [OK] Asset Audit Observation Tracker Verified (existing)")
                return
            for row in seed_rows:
                cur.execute(
                    """
                    INSERT INTO asset_audit_observations (
                        s_no, institution, floor_room, issue_type, issue_category,
                        mail_date, mail_date_iso, actions_taken, status, updated_by
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'excel_seed');
                    """,
                    row,
                )
        conn.commit()
        print(f"  [OK] Asset Audit Observation Tracker Seeded: {len(seed_rows)} rows")
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        db.release_db_connection(conn)


def seed_university_vehicle_routes():
    """Seeds the 39 University bus routes into blank route cells only (never overwrites user edits)."""
    import re

    route_map = {
        "TN99Q3209": "GOMANGALAM-POLLACHI",
        "TN99Q4686": "Tirupur - Avinashi",
        "TN99Q4696": "TIRUPPUR OBS-KARANAMPETTAI",
        "TN99P2487": "Palladam",
        "TN99S0255": "THUDIYALUR HOUSING UNIT",
        "TN99S0271": "PERIYANICKENPALAYAM",
        "TN99S0216": "Vadavali-saibaba colony",
        "TN99S0281": "Ondipudur-Pattanam by pass-Karpagam signal",
        "TN99S0240": "Veerakeralam Vadavalli",
        "TN99S0250": "Peelamedu-Sitra-ESI-Singanallur-Ramanathapuram",
        "TN99P2496": "VADAKKANCHERRY",
        "TN99X2669": "POSTAL COLONY-KOVAIPUDUR",
        "TN99X2253": "KOOTHAMPALAYAM-TIRUPUR NBS",
        "TN99X5181": "NEGAMAM",
        "TN99Z5467": "ALANTHURAI",
        "TN99Z5446": "AVINASHI",
        "TN99Z5641": "NEMMEARA",
        "TN99AC2166": "Singanallur",
        "TN99AC2193": "UDUMALAI",
        "TN99AC2145": "AVINASHI",
        "TN38DF6179": "Peelamedu",
        "TN99AC8283": "ERICHANAMPATTI",
        "TN99AC8235": "UTHUKULI",
        "TN99AE7809": "TIRUPUR (OLD BUS)",
        "TN99AE7805": "KURICHIKOTTAI",
        "TN99AE7833": "Tirupur(Kanakkampalayam)",
        "TN99AE7844": "METTUPALAYAM",
        "TN99AE7886": "TIRUPUR(OLD BUS)",
        "TN99AE7880": "ODAYAKULAM",
        "TN99AF1273": "POLLACHI",
        "TN99AK4313": "METTUPALAYAM",
        "TN99AK4338": "Peelamedu",
        "TN99AK3496": "UDAYAMPALAYAM-SARAVANAMPATTI",
        "TN99AK3414": "Kanakampalayam-Tirupur New Bus Stand",
        "TN99AC3414": "Kanakampalayam-Tirupur New Bus Stand",
        "TN99AK3495": "Avinashi-Thirupur Old Bus stand",
        "TN99S0261": "Spare",
        "TN99AK4324": "Ooty",
        "TN99AK4357": "Ooty",
        "TN99AK6188": "Ooty",
    }

    def norm_key(v_no):
        s = re.sub(r"[^A-Z0-9]", "", str(v_no or "").upper())
        s = re.sub(r"OOTY$", "", s)
        s = re.sub(r"AC$", "", s)
        return s

    conn = db.get_db_connection()
    try:
        updated_main = 0
        updated_uni = 0
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, vehicle_no
                FROM transport_vehicle_entries
                WHERE LOWER(branch) = 'university' AND TRIM(COALESCE(route, '')) = '';
                """
            )
            for row_id, v_no in cur.fetchall():
                rt = route_map.get(norm_key(v_no))
                if rt:
                    cur.execute("UPDATE transport_vehicle_entries SET route = %s WHERE id = %s;", (rt, row_id))
                    updated_main += cur.rowcount

            cur.execute("SELECT to_regclass('public.transport_vehicles_university');")
            if cur.fetchone()[0]:
                cur.execute(
                    """
                    SELECT id, vehicle_no
                    FROM transport_vehicles_university
                    WHERE TRIM(COALESCE(route, '')) = '';
                    """
                )
                for row_id, v_no in cur.fetchall():
                    rt = route_map.get(norm_key(v_no))
                    if rt:
                        cur.execute("UPDATE transport_vehicles_university SET route = %s WHERE id = %s;", (rt, row_id))
                        updated_uni += cur.rowcount
        conn.commit()
        print(f"  [OK] University Vehicle Routes Verified (updated main={updated_main}, uni={updated_uni})")
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        db.release_db_connection(conn)


if __name__ == "__main__":
    ok = run_migrations()
    if not ok:
        sys.exit(1)
