import {
  faCircleCheck,
  faFileSignature,
  faTrash,
  faTriangleExclamation,
  faUserCheck,
  faUserShield,
} from "@fortawesome/free-solid-svg-icons";
import {
  type Accessor,
  type Component,
  For,
  Show,
  createEffect,
  createMemo,
  createSignal,
  on,
  onCleanup,
} from "solid-js";

import {
  APIError,
  type CartResponse,
  type EmergencyContactParams,
  type WaiverSignature,
  urlForWaiver,
  useAddBadgeNumber,
  useCheckIn,
  useClearWaiver,
  usePromptEmergencyContact,
  usePromptWaiver,
  useRelayEmergencyContact,
  useRelayWaiver,
  useRemoveBadgeNumber,
} from "@admin/api";
import type MqttClient from "@admin/mqtt";
import { Button } from "@components/button";
import { IconAndLabel } from "@components/icon-and-label";

const PAID_STATUS = new Set(["Paid", "Comp", "Staff", "Dealer"]);

const alertOnError = (action: string) => ({
  onError: (err: Error) => {
    const reason = err instanceof APIError ? err.reason : err.message;
    alert(`Error ${action}: ${reason || "Unknown error"}`);
  },
});

/** Saves the waivers and emergency contacts that attendees submit on the terminal. */
export const useTerminalReplies = (
  mqtt: Accessor<MqttClient | undefined>,
): void => {
  const relayWaiver = useRelayWaiver();
  const relayContact = useRelayEmergencyContact();

  const saveWaiver = (payload: object | null) => {
    const { orderReference, signature, emailCopy } = (payload ||
      {}) as WaiverSignature;
    relayWaiver.mutate(
      { orderReference, signature, emailCopy: emailCopy ?? false },
      alertOnError("saving the signed waiver"),
    );
  };

  const saveContact = (payload: object | null) => {
    const { orderReference, name, relationship, phone } = (payload ||
      {}) as EmergencyContactParams;
    relayContact.mutate(
      { orderReference, name, relationship, phone },
      alertOnError("saving the emergency contact"),
    );
  };

  createEffect(() => {
    const m = mqtt();

    m?.emitter.on("notify/waiver", saveWaiver);
    m?.emitter.on("notify/emergencycontact", saveContact);

    onCleanup(() => {
      m?.emitter.off("notify/waiver", saveWaiver);
      m?.emitter.off("notify/emergencycontact", saveContact);
    });
  });
};

export const OrderCheckIn: Component<{
  entries?: CartResponse;
  onCheckedIn: () => void;
}> = (props) => {
  const checkIn = useCheckIn();
  const addBadgeNumber = useAddBadgeNumber();
  const removeBadgeNumber = useRemoveBadgeNumber();
  const promptWaiver = usePromptWaiver();
  const clearWaiver = useClearWaiver();
  const promptContact = usePromptEmergencyContact();

  const [wristBands, setWristBands] = createSignal("0");
  const [cabin, setCabin] = createSignal("");
  const [campsite, setCampsite] = createSignal("");
  const [badgeNumber, setBadgeNumber] = createSignal("");

  const orderCount = createMemo(
    () => new Set(props.entries?.result.map((badge) => badge.orderId)).size,
  );
  const order = () =>
    orderCount() === 1 ? props.entries?.result[0] : undefined;
  const orderId = createMemo(() => order()?.orderId);

  // Only when the order changes, so a cart refresh keeps what staff have typed.
  createEffect(
    on(orderId, () => {
      setWristBands(String(order()?.wristBandCountPickedUp ?? 0));
      setCabin(order()?.cabinAssignment ?? "");
      setCampsite(order()?.campsiteAssignment ?? "");
      setBadgeNumber("");
    }),
  );

  const reference = () => order()?.reference ?? "";
  const paid = () =>
    props.entries?.result.every((badge) => PAID_STATUS.has(badge.abandoned)) ??
    false;
  const wristBandCount = () => Number(wristBands());
  const validWristBands = () =>
    wristBands() !== "" &&
    Number.isInteger(wristBandCount()) &&
    wristBandCount() >= 0;

  const submitCheckIn = (ev: SubmitEvent) => {
    ev.preventDefault();
    checkIn.mutate(
      {
        orderReference: reference(),
        wristBandCount: wristBandCount(),
        cabinNumber: cabin(),
        campsite: campsite(),
      },
      { onSuccess: () => props.onCheckedIn(), ...alertOnError("checking in") },
    );
  };

  const submitBadgeNumber = (ev: SubmitEvent) => {
    ev.preventDefault();
    addBadgeNumber.mutate(
      {
        orderReference: reference(),
        badgeNumber: Number.parseInt(badgeNumber(), 10),
      },
      {
        onSuccess: () => setBadgeNumber(""),
        ...alertOnError("adding badge number"),
      },
    );
  };

  return (
    <>
      <Show when={orderCount() > 1}>
        <p class="mt-3 mb-0 text-body-secondary">
          Check-in works on one order at a time.
        </p>
      </Show>

      <Show when={order()}>
        {(entry) => (
          <div class="mt-3">
            <Show when={paid()}>
              <div class="d-flex flex-wrap gap-2 mb-2 align-items-center">
                <Show
                  when={entry().waiverPdfUrl}
                  fallback={
                    <>
                      <span class="badge text-bg-warning">
                        <IconAndLabel
                          children="No waiver on file"
                          icon={faTriangleExclamation}
                          fw
                        />
                      </span>
                      <Button
                        type="button"
                        class="btn btn-sm btn-warning"
                        loading={promptWaiver.isPending}
                        onClick={() =>
                          promptWaiver.mutate(
                            { reference: reference() },
                            alertOnError("prompting for waiver"),
                          )
                        }
                      >
                        <IconAndLabel
                          children="Prompt For Waiver"
                          icon={faFileSignature}
                          fw
                        />
                      </Button>
                    </>
                  }
                >
                  <span class="badge text-bg-success">
                    <IconAndLabel
                      children="Waiver signed"
                      icon={faCircleCheck}
                      fw
                    />
                  </span>
                  <Show
                    when={!entry().waiverPdfUrl?.startsWith("local-dev://")}
                  >
                    <a
                      class="btn btn-sm btn-outline-primary"
                      href={urlForWaiver(reference())}
                      target="_blank"
                      rel="noopener"
                    >
                      View PDF
                    </a>
                  </Show>
                  <Button
                    type="button"
                    class="btn btn-sm btn-outline-danger"
                    loading={clearWaiver.isPending}
                    onClick={() => {
                      if (confirm("Delete this signed waiver?")) {
                        clearWaiver.mutate(
                          { orderReference: reference() },
                          alertOnError("clearing waiver"),
                        );
                      }
                    }}
                  >
                    <IconAndLabel children="Clear Waiver" icon={faTrash} fw />
                  </Button>
                </Show>
              </div>

              <div class="d-flex flex-wrap gap-2 mb-2 align-items-center">
                <Show
                  when={entry().hasEmergencyContact}
                  fallback={
                    <>
                      <span class="badge text-bg-warning">
                        <IconAndLabel
                          children="No emergency contact on file"
                          icon={faTriangleExclamation}
                          fw
                        />
                      </span>
                      <Button
                        type="button"
                        class="btn btn-sm btn-warning"
                        loading={promptContact.isPending}
                        onClick={() =>
                          promptContact.mutate(
                            { reference: reference() },
                            alertOnError("prompting for emergency contact"),
                          )
                        }
                      >
                        <IconAndLabel
                          children="Collect Emergency Contact"
                          icon={faUserShield}
                          fw
                        />
                      </Button>
                    </>
                  }
                >
                  <span class="badge text-bg-success">
                    <IconAndLabel
                      children="Emergency contact on file"
                      icon={faCircleCheck}
                      fw
                    />
                  </span>
                </Show>
              </div>
            </Show>

            <form class="row g-2 align-items-end" onSubmit={submitCheckIn}>
              <div class="col">
                <label class="form-label mb-0" for="checkin-wristbands">
                  Wristbands
                </label>
                <input
                  id="checkin-wristbands"
                  type="number"
                  min="0"
                  class="form-control"
                  value={wristBands()}
                  onInput={(ev) => setWristBands(ev.currentTarget.value)}
                />
              </div>
              <div class="col">
                <label class="form-label mb-0" for="checkin-cabin">
                  Cabin #
                </label>
                <input
                  id="checkin-cabin"
                  type="text"
                  class="form-control"
                  value={cabin()}
                  onInput={(ev) => setCabin(ev.currentTarget.value)}
                />
              </div>
              <div class="col">
                <label class="form-label mb-0" for="checkin-campsite">
                  Campsite
                </label>
                <input
                  id="checkin-campsite"
                  type="text"
                  class="form-control"
                  value={campsite()}
                  onInput={(ev) => setCampsite(ev.currentTarget.value)}
                />
              </div>
              <div class="col-auto">
                <Button
                  type="submit"
                  class="btn btn-primary"
                  disabled={!paid() || !validWristBands()}
                  loading={checkIn.isPending}
                >
                  <IconAndLabel children="Check In" icon={faUserCheck} fw />
                </Button>
              </div>
            </form>

            <form
              class="row g-2 mt-1 align-items-end"
              onSubmit={submitBadgeNumber}
            >
              <div class="col">
                <label class="form-label mb-0" for="checkin-badge-number">
                  Badge #
                </label>
                <input
                  id="checkin-badge-number"
                  type="number"
                  class="form-control"
                  placeholder="Enter badge number"
                  value={badgeNumber()}
                  onInput={(ev) => setBadgeNumber(ev.currentTarget.value)}
                />
              </div>
              <div class="col-auto">
                <Button
                  type="submit"
                  class="btn btn-info"
                  disabled={Number.isNaN(Number.parseInt(badgeNumber(), 10))}
                  loading={addBadgeNumber.isPending}
                >
                  Add
                </Button>
              </div>
            </form>

            <div class="d-flex flex-wrap gap-2 mt-2">
              <For each={entry().assignedBadgeNumbers}>
                {(number) => (
                  <span class="badge text-bg-info d-flex align-items-center">
                    #{number}
                    <button
                      type="button"
                      class="btn-close ms-1"
                      aria-label={`Remove badge number ${number}`}
                      disabled={removeBadgeNumber.isPending}
                      onClick={() =>
                        removeBadgeNumber.mutate(
                          {
                            orderReference: reference(),
                            badgeNumber: number,
                          },
                          alertOnError("removing badge number"),
                        )
                      }
                    />
                  </span>
                )}
              </For>
            </div>
          </div>
        )}
      </Show>
    </>
  );
};
