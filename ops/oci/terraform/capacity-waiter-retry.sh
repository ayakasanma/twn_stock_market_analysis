#!/usr/bin/env bash
set -euo pipefail
# shellcheck disable=SC1091
source /etc/twn-stock-capacity/target.env
OCI=(/opt/oci-cli/bin/oci --auth instance_principal --region "${REGION}")
STATE_DIR=/var/lib/twn-stock-capacity
mkdir -p "${STATE_DIR}"

die() {
  printf 'capacity waiter: %s\n' "$*" >&2
  exit 1
}

instance_summary() {
  jq -c '{id:.data.id,display_name:.data."display-name",lifecycle_state:.data."lifecycle-state",shape:.data.shape,image_id:.data."image-id",availability_domain:.data."availability-domain",fault_domain:.data."fault-domain",ocpus:.data."shape-config".ocpus,memory_gb:.data."shape-config"."memory-in-gbs",freeform_tags:.data."freeform-tags"}'
}

validate_instance() {
  local payload="$1"
  if ! jq -e \
    --arg image_id "${ARM_IMAGE_OCID}" \
    --arg availability_domain "${AVAILABILITY_DOMAIN}" \
    --argjson ocpus "${TARGET_OCPUS}" \
    --argjson memory_gb "${TARGET_MEMORY_GB}" \
    '
      .data."display-name" == "twn-stock-pipeline" and
      .data.shape == "VM.Standard.A1.Flex" and
      .data."image-id" == $image_id and
      .data."availability-domain" == $availability_domain and
      .data."shape-config".ocpus == $ocpus and
      .data."shape-config"."memory-in-gbs" == $memory_gb and
      .data."freeform-tags".workload == "twn-stock-pipeline" and
      .data."freeform-tags".cost == "always-free-only" and
      .data."freeform-tags".provisioner == "capacity-waiter"
    ' <<<"${payload}" >/dev/null; then
    printf '%s\n' "${payload}" | instance_summary >&2
    die "refusing to reuse a same-name instance whose observed shape, image, capacity, AD, or tags do not match the waiter target"
  fi
}

wait_for_running_instance() {
  local instance_id="$1"
  local payload state
  for _ in $(seq 1 90); do
    payload="$("${OCI[@]}" compute instance get --instance-id "${instance_id}")"
    validate_instance "${payload}"
    state="$(jq -r '.data."lifecycle-state"' <<<"${payload}")"
    case "${state}" in
      RUNNING)
        printf '%s' "${payload}"
        return 0
        ;;
      PROVISIONING|STARTING)
        sleep 10
        ;;
      *)
        printf '%s\n' "${payload}" | instance_summary >&2
        die "same-name instance is in unexpected lifecycle state ${state}"
        ;;
    esac
  done
  die "instance did not reach RUNNING within 15 minutes"
}

active_instances_json="$("${OCI[@]}" compute instance list \
  --compartment-id "${COMPARTMENT_OCID}" \
  --display-name twn-stock-pipeline \
  --all | jq -c '[.data[] | select(."lifecycle-state" != "TERMINATED" and ."lifecycle-state" != "TERMINATING")]')"
instance_count="$(jq -r 'length' <<<"${active_instances_json}")"
[[ "${instance_count}" -le 1 ]] || {
  jq -c '.[] | {id,lifecycle_state:."lifecycle-state",shape,image_id:."image-id",availability_domain:."availability-domain",freeform_tags:."freeform-tags"}' <<<"${active_instances_json}" >&2
  die "found ${instance_count} active instances named twn-stock-pipeline; refusing ambiguous reuse"
}

instance_id=""
if [[ "${instance_count}" -eq 1 ]]; then
  instance_id="$(jq -r '.[0].id' <<<"${active_instances_json}")"
fi

pending_instance_file="${STATE_DIR}/pending-instance-id"
if [[ -s "${pending_instance_file}" ]]; then
  pending_instance_id="$(tr -d '[:space:]' <"${pending_instance_file}")"
  set +e
  pending_instance_json="$("${OCI[@]}" compute instance get --instance-id "${pending_instance_id}" 2>&1)"
  pending_instance_rc=$?
  set -e
  if [[ ${pending_instance_rc} -eq 0 ]]; then
    pending_instance_state="$(jq -r '.data."lifecycle-state"' <<<"${pending_instance_json}")"
    if [[ "${pending_instance_state}" == "TERMINATED" || "${pending_instance_state}" == "TERMINATING" ]]; then
      rm -f "${pending_instance_file}"
    else
      if [[ -n "${instance_id}" && "${instance_id}" != "${pending_instance_id}" ]]; then
        die "persisted instance ID disagrees with the sole active same-name instance"
      fi
      instance_id="${pending_instance_id}"
    fi
  elif grep -Eq 'NotAuthorizedOrNotFound|"status":[[:space:]]*404' <<<"${pending_instance_json}"; then
    rm -f "${pending_instance_file}"
  else
    printf '%s\n' "${pending_instance_json}" >&2
    die "transient error inspecting pending instance ${pending_instance_id}; retaining pending-instance-id to prevent duplicate launch"
  fi
fi

if [[ -z "${instance_id}" ]]; then
  attempt_file="${STATE_DIR}/attempt"
  attempt=0
  [[ -f "${attempt_file}" ]] && attempt="$(cat "${attempt_file}")"
  attempt="$((attempt + 1))"
  echo "${attempt}" >"${attempt_file}"
  slot="$((attempt - 1))"
  slot="$((slot % 4))"
  fault_args=()
  fault_domain="AUTO"
  if [[ ${slot} -gt 0 ]]; then
    fault_domain="FAULT-DOMAIN-${slot}"
    fault_args=(--fault-domain "${fault_domain}")
  fi
  echo "Attempt ${attempt}: launching A1 with fault domain ${fault_domain}"
  set +e
  launch_json="$("${OCI[@]}" compute instance launch \
    --availability-domain "${AVAILABILITY_DOMAIN}" \
    "${fault_args[@]}" \
    --compartment-id "${COMPARTMENT_OCID}" \
    --shape VM.Standard.A1.Flex \
    --shape-config file:///etc/twn-stock-capacity/shape-config.json \
    --subnet-id "${SUBNET_OCID}" \
    --image-id "${ARM_IMAGE_OCID}" \
    --assign-public-ip true \
    --display-name twn-stock-pipeline \
    --vnic-display-name twn-stock-pipeline \
    --hostname-label pipeline \
    --boot-volume-size-in-gbs 50 \
    --metadata file:///etc/twn-stock-capacity/target-metadata.json \
    --agent-config file:///etc/twn-stock-capacity/agent-config.json \
    --freeform-tags file:///etc/twn-stock-capacity/tags.json 2>&1)"
  launch_rc=$?
  set -e
  if [[ ${launch_rc} -ne 0 ]]; then
    printf '%s\n' "${launch_json}"
    exit "${launch_rc}"
  fi
  instance_id="$(jq -r '.data.id' <<<"${launch_json}")"
  [[ -n "${instance_id}" && "${instance_id}" != "null" ]] || die "launch returned no instance ID"
  printf '%s\n' "${instance_id}" >"${pending_instance_file}.tmp"
  mv -f "${pending_instance_file}.tmp" "${pending_instance_file}"
fi

instance_json="$(wait_for_running_instance "${instance_id}")"

volume_summary() {
  jq -c '{id:.data.id,display_name:.data."display-name",lifecycle_state:.data."lifecycle-state",size_in_gbs:.data."size-in-gbs",availability_domain:.data."availability-domain",freeform_tags:.data."freeform-tags"}'
}

validate_volume() {
  local payload="$1"
  if ! jq -e \
    --arg availability_domain "${AVAILABILITY_DOMAIN}" \
    '
      .data."display-name" == "twn-stock-data" and
      .data."availability-domain" == $availability_domain and
      .data."size-in-gbs" == 50 and
      .data."freeform-tags".workload == "twn-stock-pipeline" and
      .data."freeform-tags".cost == "always-free-only" and
      .data."freeform-tags".provisioner == "capacity-waiter"
    ' <<<"${payload}" >/dev/null; then
    printf '%s\n' "${payload}" | volume_summary >&2
    die "refusing to reuse a same-name volume whose observed size, AD, or tags do not match the waiter target"
  fi
}

wait_for_available_volume() {
  local volume_id="$1"
  local payload state
  for _ in $(seq 1 60); do
    payload="$("${OCI[@]}" bv volume get --volume-id "${volume_id}")"
    validate_volume "${payload}"
    state="$(jq -r '.data."lifecycle-state"' <<<"${payload}")"
    case "${state}" in
      AVAILABLE)
        printf '%s' "${payload}"
        return 0
        ;;
      PROVISIONING|RESTORING)
        sleep 10
        ;;
      *)
        printf '%s\n' "${payload}" | volume_summary >&2
        die "same-name volume is in unexpected lifecycle state ${state}"
        ;;
    esac
  done
  die "volume did not reach AVAILABLE within 10 minutes"
}

active_volumes_json="$("${OCI[@]}" bv volume list \
  --compartment-id "${COMPARTMENT_OCID}" \
  --display-name twn-stock-data \
  --all \
  | jq -c '[.data[] | select(."lifecycle-state" != "TERMINATED" and ."lifecycle-state" != "TERMINATING")]')"
volume_count="$(jq -r 'length' <<<"${active_volumes_json}")"
[[ "${volume_count}" -le 1 ]] || {
  jq -c '.[] | {id,lifecycle_state:."lifecycle-state",size_in_gbs:."size-in-gbs",availability_domain:."availability-domain",freeform_tags:."freeform-tags"}' <<<"${active_volumes_json}" >&2
  die "found ${volume_count} active volumes named twn-stock-data; refusing ambiguous reuse"
}

volume_id=""
if [[ "${volume_count}" -eq 1 ]]; then
  volume_id="$(jq -r '.[0].id' <<<"${active_volumes_json}")"
else
  volume_json="$("${OCI[@]}" bv volume create \
    --availability-domain "${AVAILABILITY_DOMAIN}" \
    --compartment-id "${COMPARTMENT_OCID}" \
    --display-name twn-stock-data \
    --size-in-gbs 50 \
    --freeform-tags file:///etc/twn-stock-capacity/tags.json \
    --wait-for-state AVAILABLE \
    --max-wait-seconds 600)"
  volume_id="$(jq -r '.data.id' <<<"${volume_json}")"
  [[ -n "${volume_id}" && "${volume_id}" != "null" ]] || die "volume create returned no volume ID"
fi

volume_json="$(wait_for_available_volume "${volume_id}")"

active_attachments_json="$("${OCI[@]}" compute volume-attachment list \
  --compartment-id "${COMPARTMENT_OCID}" \
  --volume-id "${volume_id}" \
  --all \
  | jq -c '[.data[] | select(."lifecycle-state" != "DETACHED" and ."lifecycle-state" != "DETACHING")]')"
attachment_count="$(jq -r 'length' <<<"${active_attachments_json}")"
[[ "${attachment_count}" -le 1 ]] || {
  jq -c '.[] | {id,instance_id:."instance-id",volume_id:."volume-id",lifecycle_state:."lifecycle-state",attachment_type:."attachment-type",device}' <<<"${active_attachments_json}" >&2
  die "found ${attachment_count} active attachments for twn-stock-data; refusing ambiguous reuse"
}

attachment_id=""
if [[ "${attachment_count}" -eq 1 ]]; then
  attachment_id="$(jq -r '.[0].id' <<<"${active_attachments_json}")"
  attached_instance_id="$(jq -r '.[0]."instance-id"' <<<"${active_attachments_json}")"
  [[ "${attached_instance_id}" == "${instance_id}" ]] || die "data volume is already attached to a different instance"
else
  attachment_json="$("${OCI[@]}" compute volume-attachment attach \
    --type paravirtualized \
    --instance-id "${instance_id}" \
    --volume-id "${volume_id}" \
    --device /dev/oracleoci/oraclevdb \
    --display-name twn-stock-data \
    --wait-for-state ATTACHED \
    --max-wait-seconds 600)"
  attachment_id="$(jq -r '.data.id' <<<"${attachment_json}")"
  [[ -n "${attachment_id}" && "${attachment_id}" != "null" ]] || die "volume attach returned no attachment ID"
fi

for _ in $(seq 1 60); do
  attachment_json="$("${OCI[@]}" compute volume-attachment get --volume-attachment-id "${attachment_id}")"
  if ! jq -e \
    --arg instance_id "${instance_id}" \
    --arg volume_id "${volume_id}" \
    '
      .data."instance-id" == $instance_id and
      .data."volume-id" == $volume_id and
      (.data."attachment-type" | ascii_downcase) == "paravirtualized" and
      .data.device == "/dev/oracleoci/oraclevdb"
    ' <<<"${attachment_json}" >/dev/null; then
    jq -c '{id:.data.id,instance_id:.data."instance-id",volume_id:.data."volume-id",lifecycle_state:.data."lifecycle-state",attachment_type:.data."attachment-type",device:.data.device}' <<<"${attachment_json}" >&2
    die "attachment does not match the intended instance, volume, type, and device"
  fi
  attachment_state="$(jq -r '.data."lifecycle-state"' <<<"${attachment_json}")"
  case "${attachment_state}" in
    ATTACHED)
      break
      ;;
    ATTACHING)
      sleep 10
      ;;
    *)
      die "attachment is in unexpected lifecycle state ${attachment_state}"
      ;;
  esac
done
[[ "${attachment_state}" == "ATTACHED" ]] || die "attachment did not reach ATTACHED within 10 minutes"

# Re-read both resources immediately before recording success so the
# authority file contains observations, not only requested values.
instance_json="$(wait_for_running_instance "${instance_id}")"
volume_json="$(wait_for_available_volume "${volume_id}")"

fault_domain="$(jq -r '.data."fault-domain"' <<<"${instance_json}")"
observed_availability_domain="$(jq -r '.data."availability-domain"' <<<"${instance_json}")"
observed_region="${REGION}"
observed_image_id="$(jq -r '.data."image-id"' <<<"${instance_json}")"
observed_shape="$(jq -r '.data.shape' <<<"${instance_json}")"
observed_ocpus="$(jq -r '.data."shape-config".ocpus' <<<"${instance_json}")"
observed_memory_gb="$(jq -r '.data."shape-config"."memory-in-gbs"' <<<"${instance_json}")"
observed_instance_tags="$(jq -c '.data."freeform-tags"' <<<"${instance_json}")"
observed_volume_size_gb="$(jq -r '.data."size-in-gbs"' <<<"${volume_json}")"
observed_volume_ad="$(jq -r '.data."availability-domain"' <<<"${volume_json}")"
observed_volume_tags="$(jq -c '.data."freeform-tags"' <<<"${volume_json}")"
observed_attachment_type="$(jq -r '.data."attachment-type" | ascii_downcase' <<<"${attachment_json}")"
observed_attachment_device="$(jq -r '.data.device' <<<"${attachment_json}")"
observed_instance_state="$(jq -r '.data."lifecycle-state"' <<<"${instance_json}")"
observed_volume_state="$(jq -r '.data."lifecycle-state"' <<<"${volume_json}")"
observed_attachment_state="$(jq -r '.data."lifecycle-state"' <<<"${attachment_json}")"

success_tmp="$(mktemp "${STATE_DIR}/success.json.tmp.XXXXXX")"
jq -n \
  --arg instance_id "${instance_id}" \
  --arg volume_id "${volume_id}" \
  --arg attachment_id "${attachment_id}" \
  --arg fault_domain "${fault_domain}" \
  --arg availability_domain "${observed_availability_domain}" \
  --arg region "${observed_region}" \
  --arg image_id "${observed_image_id}" \
  --arg shape "${observed_shape}" \
  --arg volume_availability_domain "${observed_volume_ad}" \
  --arg attachment_type "${observed_attachment_type}" \
  --arg attachment_device "${observed_attachment_device}" \
  --arg instance_lifecycle_state "${observed_instance_state}" \
  --arg volume_lifecycle_state "${observed_volume_state}" \
  --arg attachment_lifecycle_state "${observed_attachment_state}" \
  --argjson ocpus "${observed_ocpus}" \
  --argjson memory_gb "${observed_memory_gb}" \
  --argjson instance_tags "${observed_instance_tags}" \
  --argjson volume_size_gb "${observed_volume_size_gb}" \
  --argjson volume_tags "${observed_volume_tags}" \
  '{instance_id:$instance_id,volume_id:$volume_id,attachment_id:$attachment_id,fault_domain:$fault_domain,availability_domain:$availability_domain,region:$region,image_id:$image_id,shape:$shape,ocpus:$ocpus,memory_gb:$memory_gb,instance_lifecycle_state:$instance_lifecycle_state,instance_tags:$instance_tags,volume_size_gb:$volume_size_gb,volume_availability_domain:$volume_availability_domain,volume_lifecycle_state:$volume_lifecycle_state,volume_tags:$volume_tags,attachment_type:$attachment_type,attachment_device:$attachment_device,attachment_lifecycle_state:$attachment_lifecycle_state,observed:true}' \
  >"${success_tmp}"
chmod 0600 "${success_tmp}"
mv -f "${success_tmp}" "${STATE_DIR}/success.json"
rm -f "${pending_instance_file}"
systemctl disable --now twn-stock-capacity-retry.timer
echo "A1 capacity acquired; timer disabled. Import success.json resources into Terraform."
