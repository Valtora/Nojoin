/**
 * What to tell the user for each code the API answers with in place of a
 * sentence, in an error's `detail` or a sign-in redirect's query string.
 */
const ERROR_CODE_MESSAGES = new Map<string, string>(Object.entries({
  sso_state: "The sign-in took too long or was started in another browser. Please try again.",
  sso_cancelled: "Sign-in was cancelled at the identity provider.",
  sso_not_allowed: "Your account at the identity provider is not allowed to use Nojoin. Ask an administrator for access.",
  sso_no_account: "No Nojoin account is linked to this identity. Ask an administrator to create or link one.",
  sso_setup_required: "Nojoin is not set up yet. Single sign-on works once its owner has finished first-run setup.",
  sso_inactive: "This Nojoin account is deactivated.",
  sso_identity_in_use: "That identity is already linked to another Nojoin account.",
  sso_already_linked: "This account is already linked to another identity.",
  sso_account_has_no_password: "This account signs in through single sign-on and has no password.",
  invalid_token: "The identity provider's answer could not be verified. Please try again, or ask an administrator to check the SSO settings.",
  token_exchange_failed: "The identity provider refused the sign-in. Please try again.",
  provider_unreachable: "The identity provider could not be reached. Please try again later.",
  provider_error: "The identity provider is misconfigured. Ask an administrator to check the SSO settings.",
  password_login_disabled: "Password sign-in is turned off for this account. Use single sign-on instead.",
  registration_disabled: "Registration is turned off here. Use single sign-on to sign in.",
  insufficient_access: "Your access to this meeting does not allow that. Ask its owner.",
  shared_through_group: "This meeting is shared with a group you are in, so only its owner can take you off it.",
  recording_not_shelved: "This meeting is no longer archived or in the bin.",
  not_a_member_of_group: "You can share only with a group you are in.",
}));

/** The sentence for an API error code, or null for a code not known here. */
export const errorCodeMessage = (code: string): string | null =>
  ERROR_CODE_MESSAGES.get(code) ?? null;

/** Whether a text is a bare code, such as `insufficient_access`. */
export const isErrorCode = (text: string): boolean => /^[a-z0-9]+(_[a-z0-9]+)+$/.test(text);
