"""Versioned schema migrations. Never edit an applied migration; append a new one."""

MIGRATIONS: list[tuple[int, str]] = [
    (
        1,
        """
        CREATE TABLE workspaces (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE boards (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            workspace_id INTEGER NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            project_id INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE projects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            workspace_id INTEGER NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            category TEXT NOT NULL DEFAULT '',
            owners TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'planning',
            priority TEXT NOT NULL DEFAULT 'medium',
            start_date TEXT,
            due_date TEXT,
            budget REAL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE objectives (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            title TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            target_date TEXT,
            status TEXT NOT NULL DEFAULT 'open',
            created_at TEXT NOT NULL
        );

        CREATE TABLE milestones (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            title TEXT NOT NULL,
            due_date TEXT,
            status TEXT NOT NULL DEFAULT 'open',
            created_at TEXT NOT NULL
        );

        CREATE TABLE tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            title TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'todo',
            priority TEXT NOT NULL DEFAULT 'medium',
            assignee TEXT NOT NULL DEFAULT '',
            start_date TEXT,
            due_date TEXT,
            milestone_id INTEGER REFERENCES milestones(id) ON DELETE SET NULL,
            progress INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            completed_at TEXT
        );

        CREATE TABLE task_dependencies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
            depends_on_task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
            UNIQUE(task_id, depends_on_task_id)
        );

        CREATE TABLE risks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            title TEXT NOT NULL,
            likelihood INTEGER NOT NULL DEFAULT 3,
            impact INTEGER NOT NULL DEFAULT 3,
            mitigation TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'open',
            created_at TEXT NOT NULL
        );

        CREATE TABLE canvas_nodes (
            id TEXT PRIMARY KEY,
            board_id INTEGER NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
            type TEXT NOT NULL,
            x REAL NOT NULL DEFAULT 0,
            y REAL NOT NULL DEFAULT 0,
            width REAL NOT NULL DEFAULT 240,
            height REAL NOT NULL DEFAULT 140,
            data TEXT NOT NULL DEFAULT '{}',
            z INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX idx_nodes_board ON canvas_nodes(board_id);

        CREATE TABLE canvas_edges (
            id TEXT PRIMARY KEY,
            board_id INTEGER NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
            source TEXT NOT NULL,
            target TEXT NOT NULL,
            label TEXT NOT NULL DEFAULT '',
            data TEXT NOT NULL DEFAULT '{}',
            updated_at TEXT NOT NULL
        );
        CREATE INDEX idx_edges_board ON canvas_edges(board_id);

        CREATE TABLE notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            workspace_id INTEGER NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
            project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL,
            title TEXT NOT NULL,
            content TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL DEFAULT 'note',
            url TEXT NOT NULL DEFAULT '',
            tags TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            type TEXT NOT NULL,
            entity TEXT NOT NULL DEFAULT '',
            entity_id TEXT NOT NULL DEFAULT '',
            message TEXT NOT NULL DEFAULT '',
            data TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL
        );

        CREATE TABLE insight_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trigger TEXT NOT NULL,
            data_version TEXT NOT NULL,
            payload TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        """,
    ),
    (
        2,
        """
        CREATE TABLE conversations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER,
            title TEXT NOT NULL DEFAULT 'Nova conversa',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE INDEX idx_messages_conv ON messages(conversation_id);
        """,
    ),
    (
        3,
        """
        -- Project Brain 2.0: per-project memory notes written by the user/AI
        ALTER TABLE projects ADD COLUMN memory TEXT NOT NULL DEFAULT '';

        -- Knowledge Intelligence: file attachments, chunks and embeddings
        CREATE TABLE attachments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            note_id INTEGER NOT NULL REFERENCES notes(id) ON DELETE CASCADE,
            filename TEXT NOT NULL,
            stored_name TEXT NOT NULL,
            mime TEXT NOT NULL DEFAULT '',
            size INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );

        CREATE TABLE kb_chunks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            note_id INTEGER NOT NULL REFERENCES notes(id) ON DELETE CASCADE,
            chunk_index INTEGER NOT NULL,
            content TEXT NOT NULL,
            embedding TEXT,
            model TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE INDEX idx_chunks_note ON kb_chunks(note_id);

        -- AI tool proposals that need user approval before execution
        CREATE TABLE ai_proposals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id INTEGER,
            tool TEXT NOT NULL,
            arguments TEXT NOT NULL DEFAULT '{}',
            summary TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            result TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            decided_at TEXT
        );

        -- Automation Engine
        CREATE TABLE automations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            trigger_type TEXT NOT NULL,
            config TEXT NOT NULL DEFAULT '{}',
            action_type TEXT NOT NULL DEFAULT 'notify',
            action_config TEXT NOT NULL DEFAULT '{}',
            enabled INTEGER NOT NULL DEFAULT 1,
            last_run_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE automation_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            automation_id INTEGER NOT NULL REFERENCES automations(id) ON DELETE CASCADE,
            status TEXT NOT NULL DEFAULT 'ok',
            message TEXT NOT NULL DEFAULT '',
            data TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL
        );

        CREATE TABLE notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            message TEXT NOT NULL DEFAULT '',
            severity TEXT NOT NULL DEFAULT 'info',
            source TEXT NOT NULL DEFAULT 'system',
            read INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        """,
    ),
    (
        4,
        """
        -- Sprint 3: Local Project Discovery & Management
        ALTER TABLE projects ADD COLUMN source_path TEXT;
        ALTER TABLE projects ADD COLUMN source_type TEXT NOT NULL DEFAULT 'manual';
        ALTER TABLE projects ADD COLUMN discovered_id INTEGER;

        CREATE TABLE workspace_directories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            path TEXT NOT NULL UNIQUE,
            label TEXT NOT NULL DEFAULT '',
            enabled INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            last_scan_at TEXT
        );

        CREATE TABLE local_projects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            directory_id INTEGER NOT NULL REFERENCES workspace_directories(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            path TEXT NOT NULL UNIQUE,
            rel_path TEXT NOT NULL DEFAULT '',
            markers TEXT NOT NULL DEFAULT '[]',
            languages TEXT NOT NULL DEFAULT '[]',
            frameworks TEXT NOT NULL DEFAULT '[]',
            technologies TEXT NOT NULL DEFAULT '[]',
            app_type TEXT NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            readme_path TEXT NOT NULL DEFAULT '',
            readme_excerpt TEXT NOT NULL DEFAULT '',
            configs TEXT NOT NULL DEFAULT '[]',
            structure TEXT NOT NULL DEFAULT '{}',
            modules TEXT NOT NULL DEFAULT '[]',
            is_monorepo INTEGER NOT NULL DEFAULT 0,
            parent_project_id INTEGER,
            git_present INTEGER NOT NULL DEFAULT 0,
            git_branch TEXT NOT NULL DEFAULT '',
            git_last_commit_at TEXT,
            git_last_commit_msg TEXT NOT NULL DEFAULT '',
            ignored INTEGER NOT NULL DEFAULT 0,
            imported_project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL,
            analysis_status TEXT NOT NULL DEFAULT 'pending',
            fingerprint TEXT NOT NULL DEFAULT '',
            file_count INTEGER NOT NULL DEFAULT 0,
            dir_count INTEGER NOT NULL DEFAULT 0,
            last_modified_at TEXT,
            discovered_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX idx_local_dir ON local_projects(directory_id);
        CREATE INDEX idx_local_imported ON local_projects(imported_project_id);

        CREATE TABLE project_analyses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            local_project_id INTEGER NOT NULL REFERENCES local_projects(id) ON DELETE CASCADE,
            project_id INTEGER,
            status TEXT NOT NULL DEFAULT 'pending',
            stage TEXT NOT NULL DEFAULT 'pending',
            progress INTEGER NOT NULL DEFAULT 0,
            report TEXT NOT NULL DEFAULT '{}',
            error TEXT NOT NULL DEFAULT '',
            is_current INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX idx_analysis_local ON project_analyses(local_project_id);

        CREATE TABLE project_files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            local_project_id INTEGER NOT NULL REFERENCES local_projects(id) ON DELETE CASCADE,
            path TEXT NOT NULL,
            hash TEXT NOT NULL DEFAULT '',
            size INTEGER NOT NULL DEFAULT 0,
            mtime REAL NOT NULL DEFAULT 0,
            is_config INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL,
            UNIQUE(local_project_id, path)
        );
        CREATE INDEX idx_files_local ON project_files(local_project_id);
        CREATE INDEX idx_files_hash ON project_files(hash);

        CREATE TABLE project_changes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            local_project_id INTEGER NOT NULL REFERENCES local_projects(id) ON DELETE CASCADE,
            change_type TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'file',
            path TEXT NOT NULL,
            is_config INTEGER NOT NULL DEFAULT 0,
            is_structural INTEGER NOT NULL DEFAULT 0,
            hash_before TEXT NOT NULL DEFAULT '',
            hash_after TEXT NOT NULL DEFAULT '',
            size INTEGER NOT NULL DEFAULT 0,
            source TEXT NOT NULL DEFAULT 'manual',
            summary TEXT NOT NULL DEFAULT '',
            detected_at TEXT NOT NULL
        );
        CREATE INDEX idx_changes_local ON project_changes(local_project_id, id);

        CREATE TABLE workspace_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            action TEXT NOT NULL,
            target TEXT NOT NULL DEFAULT '',
            detail TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        """,
    ),
    (
        5,
        """
        -- Sprint 4: AI Provider Hub
        CREATE TABLE ai_provider_accounts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            name TEXT NOT NULL,
            base_url TEXT NOT NULL DEFAULT '',
            enabled INTEGER NOT NULL DEFAULT 1,
            config TEXT NOT NULL DEFAULT '{}',
            secret_ciphertext TEXT,
            secret_nonce TEXT,
            secret_hint TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            last_tested_at TEXT,
            last_status TEXT NOT NULL DEFAULT 'unknown',
            last_error TEXT NOT NULL DEFAULT '',
            last_latency_ms INTEGER
        );
        CREATE INDEX idx_ai_prov_kind ON ai_provider_accounts(kind);

        CREATE TABLE ai_models (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            provider_id INTEGER NOT NULL REFERENCES ai_provider_accounts(id) ON DELETE CASCADE,
            model_id TEXT NOT NULL,
            display_name TEXT NOT NULL DEFAULT '',
            capabilities TEXT NOT NULL DEFAULT '[]',
            context_window INTEGER,
            supports_images INTEGER NOT NULL DEFAULT 0,
            supports_tools INTEGER NOT NULL DEFAULT 0,
            available INTEGER NOT NULL DEFAULT 1,
            last_seen_at TEXT NOT NULL,
            UNIQUE(provider_id, model_id)
        );
        CREATE INDEX idx_ai_models_prov ON ai_models(provider_id);

        CREATE TABLE ai_routing (
            function_key TEXT PRIMARY KEY,
            provider_id INTEGER REFERENCES ai_provider_accounts(id) ON DELETE SET NULL,
            model_id TEXT NOT NULL DEFAULT '',
            fallback_provider_id INTEGER REFERENCES ai_provider_accounts(id) ON DELETE SET NULL,
            fallback_model_id TEXT NOT NULL DEFAULT '',
            timeout_seconds INTEGER NOT NULL DEFAULT 120,
            max_tokens INTEGER,
            params TEXT NOT NULL DEFAULT '{}',
            updated_at TEXT NOT NULL
        );

        CREATE TABLE ai_project_routing (
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            function_key TEXT NOT NULL,
            provider_id INTEGER REFERENCES ai_provider_accounts(id) ON DELETE SET NULL,
            model_id TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (project_id, function_key)
        );

        CREATE TABLE ai_usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            provider_id INTEGER REFERENCES ai_provider_accounts(id) ON DELETE SET NULL,
            model_id TEXT NOT NULL DEFAULT '',
            function_key TEXT NOT NULL DEFAULT '',
            project_id INTEGER,
            tokens_in INTEGER NOT NULL DEFAULT 0,
            tokens_out INTEGER NOT NULL DEFAULT 0,
            latency_ms INTEGER NOT NULL DEFAULT 0,
            cost_estimate REAL,
            reported_cost REAL,
            success INTEGER NOT NULL DEFAULT 1,
            error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE INDEX idx_ai_usage_prov ON ai_usage(provider_id, created_at);

        -- default routing rows will be seeded by service
        """,
    ),
]
