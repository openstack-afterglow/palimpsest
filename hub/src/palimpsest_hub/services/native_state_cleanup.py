"""One-use operator cleanup permits and fresh original-actor claims for held runs."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from palimpsest_hub.services.native_state_admission import _INITIAL_PROJECTION, _PROJECTION_COLUMNS, Admission
from palimpsest_hub.services.native_state_connection import (
    NATIVE_API,
    NATIVE_DATABASE,
    NATIVE_SCHEMA_VERSION,
    NativeStateError,
    acknowledged_transaction,
    require_mariadb,
)
from palimpsest_hub.services.native_state_effects import ACTIVE_INSTALLATION, SHA256_PATTERN, UUID_PATTERN
from palimpsest_hub.services.native_state_evidence import canonical_json
from palimpsest_hub.services.native_state_grants import NATIVE_INNER_DEFINER
from palimpsest_hub.services.native_state_hold import OPERATOR_ROLE, OPERATOR_USER

# Shared across permit issuance and consumption. No default-grant selection, expiry takeover,
# inferred resource adoption or charge mutation occurs on either path.
_VARIABLES = """
    DECLARE v_installation CHAR(36);
    DECLARE v_instance CHAR(36);
    DECLARE v_original VARCHAR(64);
    DECLARE v_generation VARCHAR(64);
    DECLARE v_run VARCHAR(71);
    DECLARE v_actor CHAR(32);
    DECLARE v_project CHAR(32);
    DECLARE v_server CHAR(36);
    DECLARE v_journal LONGTEXT;
    DECLARE v_journal_digest CHAR(71);
    DECLARE v_profile CHAR(71);
    DECLARE v_revision BIGINT UNSIGNED;
    DECLARE v_deadline BIGINT UNSIGNED;
    DECLARE v_now BIGINT UNSIGNED DEFAULT CAST(UNIX_TIMESTAMP(CURRENT_TIMESTAMP(6))*1000000 AS UNSIGNED);
"""

_HELD = """
    SELECT revision,user_id,project_id INTO v_revision,v_actor,v_project
        FROM palimpsest_native_environments WHERE environment_id=p_environment
            AND operation_id=p_old AND fence=p_fence AND fence<9223372036854775807 AND state='held' FOR UPDATE;
    IF v_revision IS NULL THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native cleanup does not match the held fence';
    END IF;
    SELECT instance_id INTO v_instance FROM palimpsest_native_operations
        WHERE environment_id=p_environment AND id=p_old AND fence=p_fence AND phase='held'
          AND user_id=v_actor AND project_id=v_project FOR UPDATE;
    IF v_instance IS NULL THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native cleanup does not match the held operation';
    END IF;
    -- Read immutable instance identity before the grant lock, then lock the exact instance below.
    SELECT grant_id,preparation_generation,run_id INTO v_original,v_generation,v_run
        FROM palimpsest_native_instances WHERE id=v_instance AND environment_id=p_environment
            AND created_by=v_actor AND project_id=v_project AND NOT historical;
    IF NOT COALESCE(v_run REGEXP BINARY '^native-[0-9a-f]{32}$',FALSE) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native cleanup requires an exact nonhistorical run';
    END IF;
"""


def _eligible(original: str, generation: str, actor: str, project: str, now: str, environment: str) -> str:
    return f"""
        g.cleanup_expires_us>{now} AND JSON_CONTAINS(JSON_EXTRACT(g.approval_json,'$.actions'),'"cleanup"')
        AND BINARY JSON_VALUE(g.approval_json,'$.preparation_generation')=BINARY {generation}
        AND BINARY JSON_VALUE(g.approval_json,'$.environment')=BINARY {environment}
        AND BINARY JSON_VALUE(g.approval_json,'$.user_id')=BINARY {actor}
        AND BINARY JSON_VALUE(g.approval_json,'$.project_id')=BINARY {project}
        AND ((g.grant_id={original} AND u.state<>'historical'
                  AND NOT JSON_CONTAINS_PATH(g.approval_json,'one','$.cleanup_of_grant_id'))
             OR (u.state='eligible' AND JSON_LENGTH(JSON_EXTRACT(g.approval_json,'$.actions'))=1
                  AND BINARY JSON_VALUE(g.approval_json,'$.cleanup_of_grant_id')=BINARY {original}))
    """


_GATE = f"""
    SET v_now=CAST(UNIX_TIMESTAMP(CURRENT_TIMESTAMP(6))*1000000 AS UNSIGNED);
    SELECT g.cleanup_expires_us INTO v_deadline FROM palimpsest_native_grants g
        JOIN palimpsest_native_grant_usage u USING(environment_id,grant_id)
        WHERE g.environment_id=p_environment AND g.grant_id=p_grant AND g.digest=p_grant_digest
          AND {_eligible("v_original", "v_generation", "v_actor", "v_project", "v_now", "p_environment")} FOR UPDATE;
    IF v_deadline IS NULL THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native reviewed cleanup grant is not eligible';
    END IF;
    SELECT server_id,sql_journal_json,CONCAT('sha256:',SHA2(sql_journal_json,256)),profile_digest
        INTO v_server,v_journal,v_journal_digest,v_profile FROM palimpsest_native_instances
        WHERE id=v_instance AND environment_id=p_environment AND run_id=v_run AND grant_id=v_original
            AND preparation_generation=v_generation AND created_by=v_actor AND project_id=v_project
            AND status='held' AND NOT historical FOR UPDATE;
    IF v_journal_digest IS NULL THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native cleanup does not match a held instance journal';
    END IF;
    IF EXISTS (SELECT 1 FROM palimpsest_native_effects x WHERE x.operation_id=p_old
        AND (x.state IN ('armed','uncertain') OR x.receipt_digest IS NULL))
       OR EXISTS (SELECT 1 FROM palimpsest_native_resources r WHERE r.environment_id=p_environment
            AND r.run_id=v_run AND r.state NOT IN ('confirmed','absent'))
       OR EXISTS (SELECT 1 FROM palimpsest_native_effects x WHERE x.operation_id=p_old AND x.state='confirmed'
            AND x.action IN ('nova-create','image-create','volume-create','port-create')
            AND NOT EXISTS (SELECT 1 FROM palimpsest_native_resources r WHERE r.environment_id=p_environment
                AND r.run_id=v_run AND r.role=v_run AND r.provider_id=x.provider_id
                AND r.kind=CASE x.action WHEN 'nova-create' THEN 'native_servers' WHEN 'image-create' THEN 'native_images'
                    WHEN 'volume-create' THEN 'native_volumes' WHEN 'port-create' THEN 'native_ports' END))
       OR (v_server IS NOT NULL AND NOT EXISTS (SELECT 1 FROM palimpsest_native_resources r
            WHERE r.environment_id=p_environment AND r.run_id=v_run AND r.role=v_run
              AND r.provider_id=v_server AND r.kind='native_servers')) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native cleanup requires complete prior effect and ownership evidence';
    END IF;
"""

_MARK = """
    UPDATE palimpsest_native_state_schema SET revision=revision+1 WHERE singleton=1;
    UPDATE palimpsest_native_grant_usage SET revision=revision+1 WHERE environment_id=p_environment AND grant_id=p_grant;
"""

_RECEIPT_HASH = "CONCAT('sha256:',SHA2(CONCAT(v_installation,p_environment,p_permit,v_operator,v_document),256))"

_AUTHORIZE = f"""
CREATE DEFINER='{NATIVE_INNER_DEFINER}'@'%' PROCEDURE palimpsest_native_authorize_cleanup(
    IN p_environment CHAR(36), IN p_old CHAR(36), IN p_fence BIGINT UNSIGNED,
    IN p_review CHAR(71), IN p_permit CHAR(36), IN p_grant VARCHAR(64), IN p_grant_digest CHAR(71),
    IN p_resources LONGTEXT, IN p_worker LONGTEXT
) SQL SECURITY DEFINER MODIFIES SQL DATA
permit: BEGIN
    {_VARIABLES}
    DECLARE v_operator VARCHAR(128) DEFAULT SUBSTRING_INDEX(USER(), '@', 1);
    DECLARE v_previous_actor VARCHAR(128);
    DECLARE v_digest CHAR(71);
    DECLARE v_input CHAR(71);
    DECLARE v_review_document LONGTEXT;
    DECLARE v_document LONGTEXT;
    DECLARE v_scope LONGTEXT DEFAULT '[]';
    DECLARE v_facts LONGTEXT;
    DECLARE v_item LONGTEXT;
    DECLARE v_kind VARCHAR(32);
    DECLARE v_id VARCHAR(128);
    DECLARE v_action VARCHAR(32);
    DECLARE v_provider CHAR(36);
    DECLARE v_record LONGTEXT;
    DECLARE v_remote VARCHAR(1024);
    DECLARE v_cert VARCHAR(71);
    DECLARE v_worker_evidence CHAR(71);
    DECLARE v_index INT DEFAULT 0;
    IF NOT COALESCE(v_operator REGEXP BINARY '^{OPERATOR_USER.pattern}$'
        AND p_environment REGEXP BINARY '{UUID_PATTERN}' AND p_old REGEXP BINARY '{UUID_PATTERN}' AND p_fence>0
        AND p_review REGEXP BINARY '{SHA256_PATTERN}' AND p_permit REGEXP BINARY '{UUID_PATTERN}'
        AND p_grant REGEXP BINARY '^[A-Za-z0-9][A-Za-z0-9_.-]{{0,63}}$'
        AND p_grant_digest REGEXP BINARY '{SHA256_PATTERN}'
        AND OCTET_LENGTH(p_resources)<=16384 AND JSON_VALID(p_resources)
        AND JSON_TYPE(p_resources)='ARRAY' AND JSON_LENGTH(p_resources)<=6
        AND OCTET_LENGTH(p_worker)<=512 AND JSON_VALID(p_worker)
        AND JSON_TYPE(p_worker)='OBJECT' AND JSON_LENGTH(p_worker)<=2
        AND JSON_LENGTH(p_resources)+JSON_LENGTH(p_worker)>0,FALSE) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='invalid native cleanup review identity';
    END IF;
    {ACTIVE_INSTALLATION} FOR UPDATE;
    IF v_installation IS NULL THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native cleanup authority unavailable';
    END IF;
    SET v_input=CONCAT('sha256:',SHA2(JSON_ARRAY(p_old,p_fence,p_review,p_grant,p_grant_digest,p_resources,p_worker),256));
    SELECT actor,receipt_digest,evidence_json INTO v_previous_actor,v_digest,v_document
        FROM palimpsest_native_admin_receipts WHERE receipt_id=p_permit AND installation_id=v_installation
           AND environment_id=p_environment AND action='authorize-cleanup';
    IF v_digest IS NOT NULL THEN
        IF NOT (BINARY v_previous_actor <=> BINARY v_operator AND v_digest <=> {_RECEIPT_HASH}
                AND JSON_VALUE(v_document,'$.request_digest') <=> v_input) THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native cleanup permit is bound to another review';
        END IF;
        SELECT v_digest AS receipt_digest;
        LEAVE permit;
    END IF;
    {_HELD}
    {_GATE}
    -- A new explicit operator receipt supersedes an unconsumed permit by advancing the environment revision.
    SELECT evidence_json INTO v_review_document FROM palimpsest_native_admin_receipts
        WHERE installation_id=v_installation AND environment_id=p_environment AND receipt_digest=p_review
          AND action='reconcile-hold' AND JSON_VALUE(evidence_json,'$.conclusion')='hold-retained'
          AND JSON_VALUE(evidence_json,'$.instance')=v_instance AND JSON_VALUE(evidence_json,'$.operation')=p_old
          AND JSON_VALUE(evidence_json,'$.fence')=p_fence
          AND JSON_VALUE(evidence_json,'$.after.journal')=v_journal_digest;
    IF v_review_document IS NULL OR (
          SELECT COUNT(*) FROM palimpsest_native_resources WHERE environment_id=p_environment AND run_id=v_run
            AND state='confirmed')<>JSON_LENGTH(p_resources) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native cleanup requires an exact held review and complete resource set';
    END IF;
    WHILE v_index<JSON_LENGTH(p_resources) DO
        SET v_item=JSON_EXTRACT(p_resources,CONCAT('$[',v_index,']'));
        SET v_kind=JSON_VALUE(v_item,'$.kind'),v_id=JSON_VALUE(v_item,'$.provider_id'),v_record=NULL,v_provider=NULL;
        SET v_action=CASE v_kind WHEN 'native_servers' THEN 'nova-delete' WHEN 'native_images' THEN 'image-delete'
            WHEN 'native_volumes' THEN 'volume-delete' WHEN 'native_ports' THEN 'port-delete'
            WHEN 'native_ssh_keys' THEN 'ssh-remove' WHEN 'access_rules' THEN 'ceph-remove' END;
        IF NOT COALESCE(JSON_TYPE(v_item)='OBJECT' AND JSON_LENGTH(v_item)=7 AND v_action IS NOT NULL
            AND JSON_VALUE(v_item,'$.role')=v_run AND JSON_TYPE(JSON_EXTRACT(v_item,'$.incarnation'))='INTEGER'
            AND JSON_VALUE(v_item,'$.incarnation')=1 AND JSON_VALUE(v_item,'$.state')='confirmed'
            AND JSON_VALUE(v_item,'$.binding_digest') REGEXP BINARY '{SHA256_PATTERN}'
            AND JSON_VALUE(v_item,'$.outcome_evidence') REGEXP BINARY '{SHA256_PATTERN}'
            AND v_id REGEXP BINARY '^[A-Za-z0-9][A-Za-z0-9:_.-]{{0,127}}$'
            AND EXISTS (SELECT 1 FROM JSON_TABLE(v_review_document,'$.resources[*]' COLUMNS(
                kind VARCHAR(32) PATH '$.kind', role_id VARCHAR(71) PATH '$.role',
                incarnation BIGINT UNSIGNED PATH '$.incarnation', result_state VARCHAR(16) PATH '$.after',
                provider_id VARCHAR(128) PATH '$.provider_id', binding_digest CHAR(71) PATH '$.binding_digest',
                proof CHAR(71) PATH '$.outcome_evidence'
            )) reviewed WHERE BINARY reviewed.kind=BINARY v_kind AND BINARY reviewed.role_id=BINARY v_run
               AND reviewed.incarnation=1 AND reviewed.result_state='confirmed' AND BINARY reviewed.provider_id=BINARY v_id
               AND BINARY reviewed.binding_digest=BINARY JSON_VALUE(v_item,'$.binding_digest')
               AND BINARY reviewed.proof=BINARY JSON_VALUE(v_item,'$.outcome_evidence')),FALSE)
           OR JSON_CONTAINS(v_scope,JSON_OBJECT('action',v_action)) THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native cleanup resource was not reviewed for this held run';
        END IF;
        SELECT evidence_json INTO v_record FROM palimpsest_native_resources WHERE environment_id=p_environment
            AND run_id=v_run AND kind=v_kind AND role=v_run AND incarnation=1 AND provider_id=v_id
            AND state='confirmed' AND BINARY binding_digest=BINARY JSON_VALUE(v_item,'$.binding_digest') FOR UPDATE;
        IF NOT COALESCE(BINARY JSON_VALUE(v_record,'$.id')=BINARY v_id AND
            JSON_VALUE(v_record,'$.status')='confirmed' AND JSON_VALUE(v_record,'$.project_id')=v_project,FALSE) THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native cleanup resource lacks exact persisted ownership evidence';
        END IF;
        IF v_action='ssh-remove' THEN
            IF NOT COALESCE(CHAR_LENGTH(JSON_VALUE(v_record,'$.line')) BETWEEN 1 AND 8192
                AND BINARY JSON_VALUE(v_record,'$.worker_id')=BINARY (SELECT worker_id FROM palimpsest_native_environments
                    WHERE environment_id=p_environment),FALSE) THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native cleanup SSH evidence is incomplete';
            END IF;
            SET v_facts=JSON_OBJECT('line_sha256',SHA2(JSON_VALUE(v_record,'$.line'),256),
                'run_id',v_run,'worker_id',JSON_VALUE(v_record,'$.worker_id'));
        ELSEIF v_action='ceph-remove' THEN
            IF NOT COALESCE(JSON_VALUE(v_record,'$.provider')='ceph-namespace-v1'
                AND JSON_VALUE(v_record,'$.run_role')=v_run
                AND JSON_VALUE(v_record,'$.command_pending')='false'
                AND JSON_VALUE(v_record,'$.key_digest') REGEXP BINARY '^[0-9a-f]{{64}}$'
                AND JSON_VALUE(v_record,'$.binding_digest') REGEXP BINARY '^[0-9a-f]{{64}}$',FALSE) THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native cleanup Ceph evidence is incomplete';
            END IF;
            SET v_facts=JSON_OBJECT('binding_digest',JSON_VALUE(v_record,'$.binding_digest'),'entity',v_id,'run_id',v_run);
        ELSE
            IF v_id NOT REGEXP BINARY '{UUID_PATTERN}' THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native cleanup requires an exact provider UUID';
            END IF;
            SET v_provider=v_id,v_facts=JSON_OBJECT('resource_id',v_id,'run_id',v_run);
        END IF;
        SET v_scope=JSON_ARRAY_APPEND(v_scope,'$',JSON_OBJECT('action',v_action,'provider_id',v_provider,
            'binding_digest',CONCAT('sha256:',SHA2(JSON_COMPACT(JSON_OBJECT(
                'action',v_action,'facts',JSON_QUERY(v_facts,'$'),'run',v_run)),256))));
        SET v_index=v_index+1;
    END WHILE;
    IF JSON_LENGTH(p_worker)>0 THEN
        SELECT JSON_VALUE(evidence_json,'$.remote') INTO v_remote FROM palimpsest_native_preparations
            WHERE environment_id=p_environment AND generation=v_generation;
        IF NOT COALESCE(v_remote REGEXP BINARY '^/[a-zA-Z0-9_./-]+$'
             AND LOCATE('/../',CONCAT(v_remote,'/'))=0 AND RIGHT(v_remote,1)<>'/',FALSE) THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native worker cleanup has no sealed remote identity';
        END IF;
        SET v_index=0;
        WHILE v_index<2 DO
            SET v_action=IF(v_index=0,'enrollment-revoke','carrier-remove');
            SET v_worker_evidence=JSON_VALUE(p_worker,CONCAT('$."',v_action,'"'));
            IF v_worker_evidence IS NOT NULL THEN
                IF v_worker_evidence NOT REGEXP BINARY '{SHA256_PATTERN}' THEN
                    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native worker cleanup has no typed review evidence';
                END IF;
                IF v_index=0 THEN
                    SET v_cert=JSON_VALUE(v_journal,'$.run.client_cert_sha256');
                    IF NOT COALESCE(JSON_EXTRACT(v_journal,'$.run.enrollment_intent')='true'
                            AND v_cert REGEXP BINARY '^[0-9a-f]{{64}}$',FALSE) THEN
                        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native enrollment cleanup has no sealed identity';
                    END IF;
                    SET v_facts=JSON_OBJECT('client_cert_sha256',v_cert,
                        'path',CONCAT(v_remote,'/enrollments/',v_run,'.json'),'run_id',v_run);
                ELSE
                    IF NOT COALESCE(BINARY JSON_VALUE(v_journal,'$.run.run_id')=BINARY v_run
                            AND NOT COALESCE(JSON_EXTRACT(v_journal,'$.run.carrier_removed')='true',FALSE),FALSE) THEN
                        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native carrier cleanup has no sealed run identity';
                    END IF;
                    SET v_facts=JSON_OBJECT('path',CONCAT(v_remote,'/',v_run),'run_id',v_run);
                END IF;
                SET v_scope=JSON_ARRAY_APPEND(v_scope,'$',JSON_OBJECT('action',v_action,'provider_id',NULL,
                    'binding_digest',CONCAT('sha256:',SHA2(JSON_COMPACT(JSON_OBJECT(
                        'action',v_action,'facts',JSON_QUERY(v_facts,'$'),'run',v_run)),256))));
            END IF;
            SET v_index=v_index+1;
        END WHILE;
    END IF;
    IF JSON_LENGTH(v_scope)<>JSON_LENGTH(p_resources)+JSON_LENGTH(p_worker)
       OR EXISTS (SELECT 1 FROM palimpsest_native_effects x JOIN palimpsest_native_operations o ON o.id=x.operation_id
            WHERE o.environment_id=p_environment AND o.instance_id=v_instance
              AND x.state<>'no_call' AND JSON_CONTAINS(v_scope,JSON_OBJECT('action',x.action))) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native cleanup cannot replay a prior delete or unknown action';
    END IF;
    {_MARK}
    UPDATE palimpsest_native_environments SET revision=revision+1 WHERE environment_id=p_environment;
    SET v_document=JSON_OBJECT('schema','palimpsest.native-cleanup-permit.v1','request_digest',v_input,
        'held_operation',p_old,'held_fence',CAST(p_fence AS UNSIGNED),'review_digest',p_review,
        'environment_revision',CAST(v_revision+1 AS UNSIGNED),
        'instance',v_instance,'run',v_run,'actor',v_actor,'project',v_project,'generation',v_generation,
        'journal_digest',v_journal_digest,'profile_digest',v_profile,'grant_id',p_grant,'grant_digest',p_grant_digest,
        'resources',JSON_QUERY(p_resources,'$'),'worker_evidence',JSON_QUERY(p_worker,'$'),'scope',JSON_QUERY(v_scope,'$'),
        'minimum_retention_days',90);
    SET v_digest={_RECEIPT_HASH};
    INSERT INTO palimpsest_native_admin_receipts
        (receipt_id,installation_id,environment_id,actor,action,receipt_digest,evidence_json,created_us)
        VALUES (p_permit,v_installation,p_environment,v_operator,'authorize-cleanup',v_digest,v_document,v_now);
    SELECT v_digest AS receipt_digest;
END
"""

_CLAIM = f"""
CREATE DEFINER='{NATIVE_INNER_DEFINER}'@'%' PROCEDURE palimpsest_native_claim_cleanup(
    IN p_environment CHAR(36), IN p_instance CHAR(36), IN p_permit CHAR(36),
    IN p_old CHAR(36), IN p_fence BIGINT UNSIGNED, IN p_operation CHAR(36), IN p_owner CHAR(36),
    IN p_controller VARCHAR(64), IN p_actor CHAR(32), IN p_project CHAR(32), IN p_installation CHAR(36),
    IN p_journal CHAR(71), IN p_profile CHAR(71), IN p_grant_digest CHAR(71)
) SQL SECURITY DEFINER MODIFIES SQL DATA
BEGIN
    {_VARIABLES}
    DECLARE v_document LONGTEXT;
    DECLARE v_absent_server CHAR(36);
    DECLARE v_permit_digest CHAR(71);
    DECLARE v_operator VARCHAR(128);
    DECLARE v_claim_digest CHAR(71);
    DECLARE v_claim LONGTEXT;
    DECLARE p_grant VARCHAR(64);
    IF NOT COALESCE(p_environment REGEXP BINARY '{UUID_PATTERN}' AND p_instance REGEXP BINARY '{UUID_PATTERN}'
        AND p_permit REGEXP BINARY '{UUID_PATTERN}' AND p_old REGEXP BINARY '{UUID_PATTERN}' AND p_fence>0
        AND p_operation REGEXP BINARY '{UUID_PATTERN}' AND p_owner REGEXP BINARY '{UUID_PATTERN}'
        AND p_controller REGEXP BINARY '^[A-Za-z0-9][A-Za-z0-9_.-]{{0,63}}$'
        AND p_actor REGEXP BINARY '^[0-9a-f]{{32}}$' AND p_project REGEXP BINARY '^[0-9a-f]{{32}}$'
        AND p_journal REGEXP BINARY '{SHA256_PATTERN}' AND p_profile REGEXP BINARY '{SHA256_PATTERN}'
        AND p_grant_digest REGEXP BINARY '{SHA256_PATTERN}',FALSE) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='invalid native cleanup claim identity';
    END IF;
    UPDATE palimpsest_native_admission_mutex SET revision=revision+1 WHERE name='build-api:native-admission';
    IF ROW_COUNT()<>1 THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='missing native admission mutex';
    END IF;
    {ACTIVE_INSTALLATION} FOR UPDATE;
    IF v_installation IS NULL OR NOT (v_installation <=> p_installation) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native cleanup installation changed';
    END IF;
    {_HELD}
    SELECT actor,receipt_digest,evidence_json INTO v_operator,v_permit_digest,v_document
        FROM palimpsest_native_admin_receipts WHERE receipt_id=p_permit AND installation_id=v_installation
            AND environment_id=p_environment AND action='authorize-cleanup';
    SET p_grant=JSON_VALUE(v_document,'$.grant_id');
    IF NOT COALESCE(v_permit_digest={_RECEIPT_HASH} AND v_instance=p_instance AND v_actor=p_actor AND v_project=p_project
        AND JSON_VALUE(v_document,'$.held_operation')=p_old AND JSON_VALUE(v_document,'$.held_fence')=p_fence
        AND JSON_VALUE(v_document,'$.environment_revision')=v_revision
        AND JSON_VALUE(v_document,'$.actor')=v_actor AND JSON_VALUE(v_document,'$.project')=v_project
        AND JSON_VALUE(v_document,'$.instance')=v_instance AND JSON_VALUE(v_document,'$.run')=v_run
        AND JSON_VALUE(v_document,'$.generation')=v_generation
        AND JSON_VALUE(v_document,'$.journal_digest')=p_journal AND JSON_VALUE(v_document,'$.profile_digest')=p_profile
        AND JSON_VALUE(v_document,'$.grant_digest')=p_grant_digest,FALSE) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native cleanup permit or caller changed';
    END IF;
    {_GATE}
    IF NOT (v_profile <=> p_profile AND v_journal_digest <=> p_journal) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native cleanup preflight no longer matches the held instance';
    END IF;
    IF v_server IS NOT NULL AND EXISTS (SELECT 1 FROM palimpsest_native_resources
        WHERE environment_id=p_environment AND run_id=v_run AND kind='native_servers' AND role=v_run
            AND provider_id=v_server AND state='absent') THEN
        SELECT r.provider_id INTO v_absent_server FROM palimpsest_native_resources r
            WHERE r.environment_id=p_environment AND r.run_id=v_run AND r.kind='native_servers' AND r.role=v_run
                AND r.incarnation=1 AND r.provider_id=v_server AND r.state='absent'
                AND EXISTS (SELECT 1 FROM palimpsest_native_admin_receipts a
                    WHERE a.installation_id=v_installation AND a.environment_id=p_environment AND a.action='reconcile-hold'
                        AND JSON_VALUE(a.evidence_json,'$.operation')=p_old AND JSON_VALUE(a.evidence_json,'$.fence')=p_fence
                        AND JSON_VALUE(a.evidence_json,'$.instance')=v_instance
                        AND EXISTS (SELECT 1 FROM JSON_TABLE(a.evidence_json,'$.resources[*]' COLUMNS(
                            kind VARCHAR(32) PATH '$.kind', role_id VARCHAR(71) PATH '$.role',
                            incarnation BIGINT UNSIGNED PATH '$.incarnation', result_state VARCHAR(16) PATH '$.after',
                            provider_id VARCHAR(128) PATH '$.provider_id', binding_digest CHAR(71) PATH '$.binding_digest'
                        )) reviewed WHERE BINARY reviewed.kind=BINARY r.kind AND BINARY reviewed.role_id=BINARY r.role
                            AND reviewed.incarnation=r.incarnation AND reviewed.result_state='absent'
                            AND BINARY reviewed.provider_id=BINARY r.provider_id
                            AND BINARY reviewed.binding_digest=BINARY r.binding_digest)) FOR UPDATE;
        IF v_absent_server IS NULL THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native cleanup requires reviewed exact server absence';
        END IF;
    END IF;
    {_MARK}
    SET v_claim=JSON_OBJECT('schema','palimpsest.native-cleanup-claim.v1','permit',p_permit,
        'permit_digest',v_permit_digest,'old_operation',p_old,'old_fence',CAST(p_fence AS UNSIGNED),
        'operation',p_operation,'fence',CAST(p_fence+1 AS UNSIGNED),
        'owner',p_owner,'controller',p_controller,'actor',p_actor,'project',p_project,
        'instance',v_instance,'run',v_run,'absent_server',v_absent_server,
        'scope',JSON_QUERY(v_document,'$.scope'),'minimum_retention_days',90);
    SET v_claim_digest=CONCAT('sha256:',SHA2(CONCAT(v_installation,p_environment,p_operation,v_claim),256));
    INSERT INTO palimpsest_native_admin_receipts
        (receipt_id,installation_id,environment_id,actor,action,receipt_digest,evidence_json,created_us)
        VALUES (p_operation,v_installation,p_environment,p_actor,'claim-cleanup',v_claim_digest,v_claim,v_now);
    INSERT INTO palimpsest_native_operations
        (id,environment_id,fence,instance_id,owner_nonce,project_id,user_id,controller_id,grant_id,action,
            intent_digest,phase,deadline_us)
        VALUES (p_operation,p_environment,p_fence+1,v_instance,p_owner,p_project,p_actor,p_controller,p_grant,
            'cleanup',v_claim_digest,'accepted',v_deadline);
    UPDATE palimpsest_native_environments SET revision=revision+1,fence=p_fence+1,operation_id=p_operation,state='owned'
        WHERE environment_id=p_environment;
    UPDATE palimpsest_native_instances SET status='deleting',error_code=NULL,
        server_id=IF(v_absent_server IS NULL,server_id,NULL),updated_at=UTC_TIMESTAMP(6) WHERE id=v_instance;
    SELECT 'accepted' AS verdict,v_instance AS instance_id,p_fence+1 AS fence,{_INITIAL_PROJECTION} AS projection
        FROM palimpsest_native_instances
        WHERE id=v_instance AND project_id=p_project AND created_by=p_actor AND NOT historical;
END
"""

_PEEK = f"""
CREATE DEFINER='{NATIVE_INNER_DEFINER}'@'%' PROCEDURE palimpsest_native_cleanup_permit(
    IN p_environment CHAR(36), IN p_instance CHAR(36)
) SQL SECURITY DEFINER READS SQL DATA
BEGIN
    SELECT a.receipt_id AS permit,o.id AS operation,e.fence,g.grant_id,g.digest AS grant_digest
      FROM palimpsest_native_state_schema s
      JOIN palimpsest_native_admin_receipts a ON a.installation_id=s.installation_id AND a.action='authorize-cleanup'
      JOIN palimpsest_native_environments e ON e.environment_id=a.environment_id AND e.state='held'
      JOIN palimpsest_native_operations o ON o.id=e.operation_id AND o.environment_id=e.environment_id
           AND o.fence=e.fence AND o.phase='held'
      JOIN palimpsest_native_instances i ON i.id=o.instance_id AND i.environment_id=e.environment_id
           AND i.created_by=e.user_id AND i.project_id=e.project_id AND NOT i.historical AND i.status='held'
      JOIN palimpsest_native_grants g ON g.environment_id=e.environment_id
           AND BINARY g.grant_id=BINARY JSON_VALUE(a.evidence_json,'$.grant_id')
           AND BINARY g.digest=BINARY JSON_VALUE(a.evidence_json,'$.grant_digest')
      JOIN palimpsest_native_grant_usage u ON u.environment_id=g.environment_id AND u.grant_id=g.grant_id
      WHERE s.singleton=1 AND s.schema_version={NATIVE_SCHEMA_VERSION} AND s.writer_protocol={NATIVE_SCHEMA_VERSION}
        AND s.custody_mode='sql_active' AND EXISTS (SELECT 1 FROM palimpsest_native_admin_receipts aa
            WHERE aa.installation_id=s.installation_id AND aa.action='activate' AND aa.receipt_digest=s.activation_receipt)
        AND BINARY e.environment_id=BINARY p_environment AND BINARY i.id=BINARY p_instance
        AND JSON_VALUE(a.evidence_json,'$.environment_revision')=e.revision
        AND BINARY JSON_VALUE(a.evidence_json,'$.held_operation')=BINARY o.id
        AND JSON_VALUE(a.evidence_json,'$.held_fence')=e.fence
        AND BINARY JSON_VALUE(a.evidence_json,'$.instance')=BINARY i.id
        AND BINARY a.receipt_digest=BINARY CONCAT('sha256:',SHA2(
            CONCAT(s.installation_id,e.environment_id,a.receipt_id,a.actor,a.evidence_json),256))
        AND {_eligible("i.grant_id", "i.preparation_generation", "e.user_id", "e.project_id", "UNIX_TIMESTAMP(CURRENT_TIMESTAMP(6))*1000000", "e.environment_id")}
      LIMIT 2;
END
"""


async def install_cleanup_routines(ddl: AsyncConnection) -> None:
    await require_mariadb(ddl)
    if await ddl.scalar(text("SELECT DATABASE()")) != NATIVE_DATABASE:
        raise NativeStateError("cleanup requires the dedicated native database")
    definer = f"'{NATIVE_INNER_DEFINER}'@'%'"
    for suffix, privilege in {
        "admission_mutex": "SELECT (name, revision), UPDATE (revision)",
        "environments": "SELECT (user_id, project_id, worker_id), UPDATE (fence)",
        "instances": f"SELECT (preparation_generation, profile_digest, {_PROJECTION_COLUMNS}), UPDATE (server_id)",
        "preparations": "SELECT (environment_id, generation, evidence_json)",
        "grants": "SELECT (environment_id, grant_id, digest, approval_json, cleanup_expires_us)",
        "grant_usage": "SELECT (state)",
        "operations": "INSERT",
    }.items():
        await ddl.execute(text(f"GRANT {privilege} ON {NATIVE_DATABASE}.palimpsest_native_{suffix} TO {definer}"))
    api = f"'{NATIVE_API}'@'%'"
    for name, routine, principal in (
        ("authorize_cleanup", _AUTHORIZE, OPERATOR_ROLE),
        ("claim_cleanup", _CLAIM, api),
        ("cleanup_permit", _PEEK, api),
    ):
        await ddl.execute(text(routine))
        await ddl.execute(
            text(f"GRANT EXECUTE ON PROCEDURE {NATIVE_DATABASE}.palimpsest_native_{name} TO {definer}, {principal}")
        )


async def authorize_cleanup(
    engine: AsyncEngine,
    environment: str,
    operation: str,
    fence: int,
    review_receipt: str,
    authorization_receipt: str,
    grant_id: str,
    grant_digest: str,
    resources: list[dict],
    *,
    worker_effects: dict[str, str] | None = None,
) -> str:
    """Store a named operator's explicit typed permit. This never acquires an executor fence."""

    async def execute(conn: AsyncConnection) -> str:
        return (
            await conn.execute(
                text(
                    "CALL palimpsest_native_authorize_cleanup(:env,:op,:fence,:review,:permit,:grant,:digest,:resources,:worker)"
                ),
                {
                    "env": environment,
                    "op": operation,
                    "fence": fence,
                    "review": review_receipt,
                    "permit": authorization_receipt,
                    "grant": grant_id,
                    "digest": grant_digest,
                    "resources": canonical_json(resources).decode(),
                    "worker": canonical_json(worker_effects or {}).decode(),
                },
            )
        ).scalar_one()

    return await acknowledged_transaction(engine, execute)


async def cleanup_permit(conn: AsyncConnection, environment: str, instance: str) -> dict | None:
    """Read a candidate never treated as authority by the claim routine."""
    rows = (
        (
            await conn.execute(
                text("CALL palimpsest_native_cleanup_permit(:env,:instance)"),
                {"env": environment, "instance": instance},
            )
        )
        .mappings()
        .all()
    )
    return dict(rows[0]) if len(rows) == 1 else None


async def claim_cleanup(
    engine: AsyncEngine,
    *,
    environment: str,
    instance: str,
    permit: str,
    old_operation: str,
    old_fence: int,
    operation: str,
    owner: str,
    controller: str,
    actor: str,
    project: str,
    installation: str,
    journal_digest: str,
    profile_digest: str,
    grant_digest: str,
) -> Admission:
    """Consume an exact permit once. No successful replay can authorize redispatch."""
    values = locals().copy()
    del values["engine"]

    async def execute(conn: AsyncConnection) -> Admission:
        row = (
            await conn.execute(
                text(
                    "CALL palimpsest_native_claim_cleanup(:environment,:instance,:permit,:old_operation,:old_fence,"
                    ":operation,:owner,:controller,:actor,:project,:installation,:journal_digest,:profile_digest,:grant_digest)"
                ),
                values,
            )
        ).one()
        if row.verdict != "accepted" or row.instance_id != instance or row.fence != old_fence + 1:
            raise NativeStateError("native cleanup returned a mismatched fence")
        return Admission.from_row(row, accepted_status="deleting")

    return await acknowledged_transaction(engine, execute)
