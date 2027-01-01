// ────────────────────────────────────────────────────
// This is a Single Page Application built with vanilla
// JavaScript and Handlebars, styled using Bootstrap.
// No npm, bundlers, or build tools are required. The
// implementation prioritizes clarity and ease of
// extension, favoring straightforward, verbose code
// over complex abstractions (e.g., React-style
// destructuring patterns).
//
// New features can be added by following existing code
// patterns, making it easy to extend and maintain.
// Because no build step is required, functionality can
// be tested or invoked directly from the browser's
// developer console.
// ────────────────────────────────────────────────────


// ────────────────────────────────────────────────────
// Global Constants
// ────────────────────────────────────────────────────

const ROUTE_PREFIX = "/clients/jhe-admin/";
const DEFAULT_ROUTE = "organizations";
const API_PATH = "/api/v1";

const ROUTES = {
  "jhe-settings": {
    label: "System Settings",
    iconClass: "bi-gear",
    action: "renderJheSettings",
    superuserOnly: true,
  },
  practitioners: {
    label: "Practitioners",
    iconClass: "bi-person-badge",
    action: "renderPractitioners",
    superuserOnly: true,
  },
  organizations: {
    label: "Organizations",
    iconClass: "bi-diagram-3",
    action: "renderOrganizations",
  },
  patients: {
    label: "Patients",
    iconClass: "bi-person-vcard",
    action: "renderPatients",
  },
  studies: {
    label: "Studies",
    iconClass: "bi-journals",
    action: "renderStudies",
  },
  observations: {
    label: "OMH / IEEE 1752",
    iconClass: "bi-database",
    action: "renderObservations",
  },
  fhir: {
    label: "FHIR Resources",
    iconClass: "bi-fire",
    action: "renderFhir",
  },
  clients: {
    label: "Clients",
    iconClass: "bi-box",
    action: "renderClients",
  },
  "data-sources": {
    label: "Data Sources",
    iconClass: "bi-boxes",
    action: "renderDataSources",
  },
  ehrs: {
    label: "EHRs",
    iconClass: "bi-hospital",
    action: "renderEhrVendors",
    superuserOnly: true,
  },
  debug: {
    label: "Debug",
    iconClass: "bi-bug",
    action: "renderDebug",
    superuserOnly: true,
  },
  profile: {
    mainMenu: false,
    action: "renderProfile",
  }
};

// ────────────────────────────────────────────────────
// Global Vars
// ────────────────────────────────────────────────────

const actions = {
  renderJheSettings,
  renderPractitioners,
  renderOrganizations,
  renderPatients,
  renderStudies,
  renderObservations,
  renderFhir,
  renderClients,
  renderDataSources,
  renderEhrVendors,
  renderDebug,
  renderProfile,
};
let crudModal;
let store = {};
let userProfile = {};
let signingOut = false;
let showDelayedElementsTimeoutId = null;
let navLoadingOverlayCounter = 0;

// ────────────────────────────────────────────────────
// Common
// ────────────────────────────────────────────────────

async function app() {
  let currentRouteAndParams = getCurrentRouteAndParams();
  if (!ROUTES[currentRouteAndParams.route])
    currentRouteAndParams.route = DEFAULT_ROUTE;
  await nav(currentRouteAndParams.route, currentRouteAndParams.params);
}

function showNavLoadingOverlay() {
  const overlay = document.getElementById("navLoadingOverlay");
  if (overlay) {
    const shouldStartTimer = navLoadingOverlayCounter === 0;
    navLoadingOverlayCounter++;

    overlay.style.display = "flex";

    const closeButton = document.getElementById("cancelLoadingBtn");
    if (closeButton) closeButton.style.display = "none";

    if (shouldStartTimer && showDelayedElementsTimeoutId) {
      clearTimeout(showDelayedElementsTimeoutId);
      showDelayedElementsTimeoutId = null;
    }

    if (shouldStartTimer) {
      showDelayedElementsTimeoutId = setTimeout(() => {
        if (navLoadingOverlayCounter > 0 && closeButton) {
          closeButton.style.display = "block";
          setTimeout(() => closeButton.focus(), 50);
        }
        showDelayedElementsTimeoutId = null;
      }, 10000);
    }
  }
}

function hideNavLoadingOverlay() {
  const overlay = document.getElementById("navLoadingOverlay");
  if (overlay) {
    navLoadingOverlayCounter = Math.max(0, navLoadingOverlayCounter - 1);

    if (navLoadingOverlayCounter <= 0) {
      navLoadingOverlayCounter = 0;
      overlay.style.display = "none";

      if (showDelayedElementsTimeoutId) {
        clearTimeout(showDelayedElementsTimeoutId);
        showDelayedElementsTimeoutId = null;
      }

      const closeButton = document.getElementById("cancelLoadingBtn");
      if (closeButton) closeButton.style.display = "none";
    }
  }
}

async function nav(newRoute, queryParams, appendQueryParams) {
  showNavLoadingOverlay();
  try {
    // Block non-superusers from navigating to superuser-only routes
    if (ROUTES[newRoute]?.superuserOnly) {
      if (!userProfile || !userProfile.email) {
        userProfile = await getUserProfile();
      }
      if (!userProfile.isSuperuser) {
        newRoute = DEFAULT_ROUTE;
      }
    }

    const newRouteSettings = ROUTES[newRoute];
    const current = getCurrentRouteAndParams();

    if (!queryParams) {
      queryParams = appendQueryParams
        ? { ...current.params, ...appendQueryParams }
        : {};
    }

    console.log(`nav() - queryParams: ${JSON.stringify(queryParams)}`);

    const bodyTemplate = Handlebars.compile(
      document.getElementById("t-body").innerHTML
    );

    // Ensure user is authenticated
    if (!(await userManager.getUser())) {
      // If a prior sign-in failed (eg. an OAuth error from the server), show it
      // instead of silently re-redirecting, which would loop indefinitely (#192).
      const authError = getAuthError();
      if (authError) {
        displayError(authError);
        return;
      }
      console.log("nav() - no user found, calling signinRedirect()");
      await userManager.signinRedirect();
      return;
    }

    // Render main content for the route
    const mainContent = await actions[newRouteSettings.action](queryParams);

    // Remove any existing main content
    const oldMain = document.getElementById("mainContent");
    if (oldMain) oldMain.remove();

    // Build nav items (hide superuser-only routes for non-superusers)
    if (!userProfile || !userProfile.email) {
      userProfile = await getUserProfile();
    }
    const navItems = Object.entries(ROUTES)
      .filter(
        ([, settings]) =>
          settings.mainMenu !== false &&
          (!settings.superuserOnly || userProfile.isSuperuser),
      )
      .map(([route, settings]) => ({
        ...settings,
        active: route === newRoute,
        route,
      }));

    // Replace body content
    const baseBody = document.getElementById("baseBody");
    document
      .querySelectorAll("#baseBody > main")
      .forEach((child) => baseBody.removeChild(child));

    document
      .getElementById("baseBody")
      .insertAdjacentHTML(
        "afterbegin",
        bodyTemplate({ navItems, mainContent })
      );

    // Post-render hooks
    renderUserProfile();
    document.getElementById("jheVersion").textContent = CONSTANTS.JHE_VERSION;

    const crudModalElement = document.getElementById(`${newRoute}-crudModal`);
    if (crudModalElement) {
      crudModal = new bootstrap.Modal(crudModalElement, {});

      // avoid duplicate listeners on re-render
      if (!crudModalElement.dataset.shownHookBound) {
        crudModalElement.dataset.shownHookBound = "1";
        crudModalElement.addEventListener("shown.bs.modal", () => {
          window.MODAL_SHOWN_HANDLERS?.[newRoute]?.(crudModalElement);
        });
      }
    }

    if (
      queryParams.create ||
      queryParams.read ||
      queryParams.update ||
      queryParams.delete
    ) {
      crudModal.show();
    }

    // Push history if route/params changed
    if (
      newRoute !== current.route ||
      !isShallowEq(queryParams, current.params)
    ) {
      // Strip null values (e.g. studyId: null means "All Studies" — present as a key
      // to suppress settings restoration, but must not appear in the URL as "studyId=null")
      const urlParams = Object.fromEntries(
        Object.entries(queryParams).filter(([, v]) => v != null)
      );
      window.history.pushState(
        {},
        "",
        ROUTE_PREFIX +
          newRoute +
          // "~" is unreserved in RFC 3986 and needs no encoding, but URLSearchParams
          // percent-encodes it anyway. Put it back so the "~" that marks a JHE system param
          // (as opposed to a FHIR search param) stays readable in the address bar.
          "?" +
          new URLSearchParams(urlParams).toString().replace(/%7E/g, "~")
      );
    }
  } catch (e) {
    console.error(e);
    displayError(e?.message || e);
  } finally {
    hideNavLoadingOverlay();
  }
}

function navReload() {
  clearModalValidationErrors();
  if (crudModal._isShown) crudModal.hide();
  const currentRouteAndParams = getCurrentRouteAndParams();
  return nav(currentRouteAndParams.route, currentRouteAndParams.params);
}

function navReloadModal() {
  const currentRouteAndParams = getCurrentRouteAndParams();
  // just re-fetch current route content without hiding modal
  crudModal.hide();
  crudModal.show();
  const params = currentRouteAndParams.params;
  nav(currentRouteAndParams.route, params);
}

window.addEventListener("popstate", function (event) {
  console.log("popstate EventListener", JSON.stringify(event));
  if (!signingOut) navReload(); // see signOut() for explanation
});

async function navReturnFromCrud() {
  const currentRouteAndParams = getCurrentRouteAndParams();
  const params = Object.fromEntries(
    Object.entries(currentRouteAndParams.params).filter(([k]) =>
      ["organizationId", "tloId"].includes(k)
    )
  );
  crudModal.hide(); // This returns immediately but kicks of an async process
  await new Promise((resolve) => setTimeout(resolve, 600)); // wait for modal to hide (300 ms)
  // Must await: a caller that navigates again right after (e.g. patient lookup -> create,
  // which passes lookedUpEmail) would otherwise race this detached nav and the later one
  // could be clobbered, dropping the looked-up email from the create form.
  await nav(currentRouteAndParams.route, params);
}

function getCurrentRouteAndParams() {
  let currentRoute = window.location.pathname.substring(ROUTE_PREFIX.length);
  if (currentRoute.endsWith("/")) currentRoute = currentRoute.slice(0, -1);
  const params = Object.fromEntries(
    new URLSearchParams(document.location.search)
  );
  return {
    route: currentRoute,
    params: params,
  };
}

// `options.handledStatuses` lists response statuses the CALLER will deal with itself: the raw
// response is returned untouched instead of being turned into a page-level error alert. Use it
// only for a status that is an expected outcome of the request rather than a fault (e.g. the 403
// a FHIR search returns for a Patient ID the practitioner may not see).
// `options.sensitive` keeps the request body out of the console log (eg a private key).
async function apiRequest(method, resourcePath, query, extraHeaders, options) {
  console.log(
    `apiRequest: ${method} ${resourcePath} ${options && options.sensitive ? "[body not logged]" : JSON.stringify(query)}`
  );
  const handledStatuses = (options && options.handledStatuses) || [];
  const headers = {
    "Cache-Control": "no-cache",
    ...(extraHeaders || {}),
  };
  const user = await userManager.getUser();
  if (user) headers["Authorization"] = `Bearer ${user.access_token}`;
  // FHIR resources are served at the site root (e.g. /FHIR/R5/Patient), not under API_PATH.
  let url = resourcePath.startsWith("FHIR")
    ? "/" + resourcePath
    : API_PATH + "/" + resourcePath;
  let body;
  if (query) {
    if (method === "GET") {
      url = `${url}?${new URLSearchParams(query).toString()}`;
    } else {
      headers["Content-Type"] = "application/json";
      body = JSON.stringify(query);
    }
  }
  let response = null;
  try {
    response = await fetch(url, {
      method: method,
      headers: headers,
      body: body,
    });
    console.log(
      `apiRequest response: ${response.status} ${response.statusText}`
    );
    if (handledStatuses.includes(parseInt(response.status))) {
      return response;
    }
    // Unauthorized
    if (parseInt(response.status) == 401) {
      // Don't re-redirect into a failed OAuth flow (#192) - surface the error.
      const authError = getAuthError();
      if (authError) {
        displayError(authError);
        return;
      }
      await userManager.signinRedirect();
      return;
    } else if (parseInt(response.status) == 400) {
      displayModalValidationError(await response.json());
      return;
    } else if (parseInt(response.status) > 299) {
      const message = await extractApiErrorMessage(response);
      // Expected 4xx conditions raised from an open modal (e.g. "Practitioner
      // not found" when adding a user) belong in that modal's banner, not the
      // alarming page-level "click Refresh" alert. Server faults still use it.
      if (parseInt(response.status) < 500 && document.querySelector(".modal.show")) {
        displayModalValidationError([message]);
      } else {
        displayError(message);
      }
      return;
    }
  } catch (error) {
    displayError(error);
    console.log(`apiRequest Error: ${error}`);
  }
  return response;
}

function displayError(messageDetail) {
  const MESSAGE =
    "An Error has occured. Please click your browser Refresh button and try again.";
  const e = document.getElementById("errorAlert");
  e.innerHTML = `${MESSAGE}<br/><small>Detail: ${messageDetail}</small>`;
  e.style.display = "block";
}

function displayModalValidationError(messages) {
  let htmlMesssage = "";
  if (Array.isArray(messages)) {
    htmlMesssage = messages.join("; ");
  } else {
    Object.keys(messages).forEach((field) => {
      htmlMesssage += `<li>${field} - ${messages[field][0]}</li>`;
    });
  }
  document.querySelectorAll(".validationError").forEach((e) => {
    e.innerHTML = `<small>Validation Error(s): ${htmlMesssage}</small>`;
    e.style.display = "block";
  });
}

function clearModalValidationErrors() {
  document.querySelectorAll(".validationError").forEach((e) => {
    e.style.display = "none";
  });
}

// Page-level (non-modal) notice. Render guards return this markup as content
// (the body shell re-renders after they run, so a live element would be wiped);
// list actions that fire after render call displayPageNotice() on #pageNotice.
function pageNoticeMarkup(message) {
  return `<div class="alert alert-warning" role="alert"><small>${message}</small></div>`;
}

function displayPageNotice(message) {
  const e = document.getElementById("pageNotice");
  if (!e) return;
  e.innerHTML = pageNoticeMarkup(message);
  e.style.display = "block";
}

function clearPageNotice() {
  const e = document.getElementById("pageNotice");
  if (e) e.style.display = "none";
}

async function extractApiErrorMessage(response) {
  try {
    const body = await response.json();
    if (typeof body === "string") return body;
    return body.error || body.detail || response.statusText;
  } catch {
    return response.statusText;
  }
}

async function hasOrganizationPermission(
  selectedOrganization,
  organizationId,
  permission
) {
  let role = selectedOrganization?.currentUserRole;
  if (!role && organizationId) {
    try {
      const organizationResponse = await apiRequest(
        "GET",
        `organizations/${organizationId}`
      );
      const organization = await organizationResponse.json();
      role = organization?.currentUserRole;
    } catch {
      return false;
    }
  }
  return role ? ifRoleCan(role, permission) : false;
}

async function hasGlobalPermission(permission) {
  if ((await getUserProfile()).isSuperuser) {
    return ifRoleCan("super_user", permission);
  }
  return false;
}

// ────────────────────────────────────────────────────
// User Profile
// ────────────────────────────────────────────────────

async function getUserProfile() {
  const user = await userManager.getUser();
  const userProfileResponse = await apiRequest("GET", `users/profile`);
  const localUserProfile = await userProfileResponse.json();
  if (parseInt(user.profile.sub) !== parseInt(localUserProfile.id)) signOut();
  return localUserProfile;
}

async function renderUserProfile() {
  if (!userProfile || !userProfile.email) {
    userProfile = await getUserProfile();
  }
  let displayName = userProfile.email.substring(0, 12) + "...";
  // if (userProfile.firstName && userProfile.lastName) {
  //   displayName = `${userProfile.firstName} ${userProfile.lastName}`
  // }
  document.getElementById("profileUsername").textContent = displayName;
}

// userManager.removeUser() raises an event which triggers
// the popstate listner which calls navReload to catch back
// button events. Skip this for signout otherwise redirect
// is never processed.
async function signOut() {
  signingOut = true;
  await userManager.removeUser();
  this.document.location = "/accounts/logout";
}

// ────────────────────────────────────────────────────
// Permission helper (must appear before any render*())
// ────────────────────────────────────────────────────
function ifRoleCan(role, permission) {
  return (CONSTANTS.ROLE_PERMISSIONS[role] || []).includes(permission);
}

// ────────────────────────────────────────────────────
// Organizations
// ────────────────────────────────────────────────────

async function renderOrganizations(queryParams) {
  const content = Handlebars.compile(
    document.getElementById("t-organizations").innerHTML
  );
  const topLevelOrganizationsResponse = await apiRequest(
    "GET",
    "organizations",
    {
      partOf: CONSTANTS.ORGANIZATION_TOP_LEVEL_PART_OF_ID,
    }
  );
  const topLevelOrganizationsPaginated =
    await topLevelOrganizationsResponse.json();
  let topLevelOrganizationsSelect = topLevelOrganizationsPaginated.results;

  // The top-level select + tree only reach organizations below a TLO the user has a
  // direct role in. A member/viewer of a sub-org several levels down may have no role
  // anywhere in that chain, leaving them no way to reach their own org through that
  // navigation -- so also offer a flat shortcut straight to every org they belong to.
  const ownOrganizationsResponse = await apiRequest("GET", "users/organizations");
  const myOrganizations = (await ownOrganizationsResponse.json()).map(
    (organization) => {
      organization.canManage = ifRoleCan(
        organization.currentUserRole,
        "organization.manage_for_practitioners"
      );
      return organization;
    }
  );

  let organizationTreeChildren = [];
  let canManagePractitionersInOrg;
  let organizationRecord = null;
  // If a top level organization is selected
  if (queryParams.tloId && queryParams.tloId != 0) {
    topLevelOrganizationsSelect = topLevelOrganizationsSelect.map(
      (organization) => {
        organization.selected = organization.id === parseInt(queryParams.tloId);
        return organization;
      }
    );
    const organizationRecordResponse = await apiRequest(
      "GET",
      `organizations/${queryParams.tloId}`
    );
    organizationRecord = await organizationRecordResponse.json();
    organizationRecord.typeSelect = buildSelectOptions(
      CONSTANTS.ORGANIZATION_TYPES,
      organizationRecord.type,
      ["root"]
    );
    if (organizationRecord && organizationRecord.currentUserRole) {
      canManagePractitionersInOrg = ifRoleCan(
        organizationRecord.currentUserRole,
        "organization.manage_for_practitioners"
      );

      // The tree endpoint requires a direct role in this org -- an org that's only
      // visible as an ancestor of one the user belongs to (no currentUserRole) has
      // no accessible tree, so don't ask for one.
      const organizationTreeResaponse = await apiRequest(
        "GET",
        `organizations/${queryParams.tloId}/tree`
      );
      const organizationTree = await organizationTreeResaponse.json();
      // Each node's manage permission is based on the user's role in that node
      // itself, not the top-level organization (a manager of a sub-org may have
      // no role in the root). Annotate every node so the tree can show the right
      // action icons per node.
      const annotateCanManage = (organizations) => {
        (organizations || []).forEach((organization) => {
          organization.canManage = ifRoleCan(
            organization.currentUserRole,
            "organization.manage_for_practitioners"
          );
          annotateCanManage(organization.children);
        });
      };
      annotateCanManage(organizationTree.children);
      organizationTreeChildren = organizationTree.children;
    }
  }

  // An org already reachable in the currently displayed tree (the selected TLO plus
  // whatever descendants it revealed) doesn't need to also appear in the "Your
  // organizations" shortcut -- that's only useful for orgs the tree can't reach.
  const treeVisibleOrganizationIds = new Set();
  if (queryParams.tloId && queryParams.tloId != 0) {
    treeVisibleOrganizationIds.add(parseInt(queryParams.tloId));
    const collectTreeIds = (organizations) => {
      (organizations || []).forEach((organization) => {
        treeVisibleOrganizationIds.add(organization.id);
        collectTreeIds(organization.children);
      });
    };
    collectTreeIds(organizationTreeChildren);
  }
  const myOrganizationsNotInTree = myOrganizations.filter(
    (organization) => !treeVisibleOrganizationIds.has(organization.id)
  );

  let partOfId, partOfName;

  if (queryParams.create) {
    if (
      queryParams.partOf &&
      queryParams.partOf == CONSTANTS.ORGANIZATION_TOP_LEVEL_PART_OF_ID
    ) {
      partOfId = CONSTANTS.ORGANIZATION_TOP_LEVEL_PART_OF_ID;
      partOfName = CONSTANTS.ORGANIZATION_TOP_LEVEL_PART_OF_LABEL;
    } else {
      if (queryParams.tloId) {
        partOfId = queryParams.partOf ? queryParams.partOf : queryParams.id;
        const organizationRecordPartOfResponse = await apiRequest(
          "GET",
          `organizations/${partOfId}`
        );
        const organizationRecordPartOf =
          await organizationRecordPartOfResponse.json();
        partOfId = organizationRecordPartOf.id;
        partOfName = organizationRecordPartOf.name;
      } else {
        partOfId = CONSTANTS.ORGANIZATION_TOP_LEVEL_PART_OF_ID;
        partOfName = CONSTANTS.ORGANIZATION_TOP_LEVEL_PART_OF_LABEL;
      }
    }
    organizationRecord = {
      partOfId: partOfId,
      partOfName: partOfName,
      typeSelect: buildSelectOptions(CONSTANTS.ORGANIZATION_TYPES, null, [
        "root",
      ]),
    };
  } else if (queryParams.update || queryParams.read || queryParams.delete) {
    const organizationRecordResponse = await apiRequest(
      "GET",
      `organizations/${queryParams.id}`
    );
    organizationRecord = await organizationRecordResponse.json();
    organizationRecord.typeSelect = buildSelectOptions(
      CONSTANTS.ORGANIZATION_TYPES,
      organizationRecord.type,
      ["root"]
    );
    if (organizationRecord && organizationRecord.currentUserRole) {
      canManagePractitionersInOrg = ifRoleCan(
        organizationRecord.currentUserRole,
        "organization.manage_for_practitioners"
      );
    }
    if (
      organizationRecord.partOf == CONSTANTS.ORGANIZATION_TOP_LEVEL_PART_OF_ID
    ) {
      organizationRecord.partOfName =
        CONSTANTS.ORGANIZATION_TOP_LEVEL_PART_OF_LABEL;
    } else {
      const organizationRecordParentResponse = await apiRequest(
        "GET",
        `organizations/${organizationRecord.partOf}`
      );
      const organizationRecordParent =
        await organizationRecordParentResponse.json();
      organizationRecord.partOfName = organizationRecordParent.name;
    }

    if (queryParams.read) {
      // The member roster requires "organization.view_members" (managers/members, not
      // viewers, and not an org where the user has no direct role at all -- e.g. one
      // that's only visible as an ancestor of an org they belong to).
      if (ifRoleCan(organizationRecord.currentUserRole, "organization.view_members")) {
        const organizationUsersResponse = await apiRequest(
          "GET",
          `organizations/${queryParams.id}/users`
        );
        organizationRecord.users = await organizationUsersResponse.json();
      } else {
        organizationRecord.users = [];
        organizationRecord.usersHidden = true;
      }

      // Studies require a direct role in this org, same as the tree.
      if (organizationRecord.currentUserRole) {
        const organizationStudiesResponse = await apiRequest(
          "GET",
          `organizations/${queryParams.id}/studies`
        );
        organizationRecord.studies = await organizationStudiesResponse.json();
      } else {
        organizationRecord.studies = [];
        organizationRecord.studiesHidden = true;
      }
    }
  }

  Handlebars.registerPartial(
    "recursiveOrganizationTree",
    document.getElementById("t-recursiveOrganizationTree").innerHTML
  );

  Handlebars.registerPartial(
    "crudButton",
    document.getElementById("t-crudButton").innerHTML
  );

  const renderParams = {
    ...queryParams,
    topLevelOrganizationsSelect: topLevelOrganizationsSelect,
    myOrganizations: myOrganizationsNotInTree,
    children: organizationTreeChildren,
    organizationRecord: organizationRecord,
    canManagePractitionersInOrg: canManagePractitionersInOrg,
    canCreateTopLevelOrganization: await hasGlobalPermission(
      "organization.create_top_level"
    ),
  };

  return content(renderParams);
}

function validateOrganizationForm() {
  const errors = [];
  const name =
    document.getElementById("organizationName")?.value?.trim() || "";
  const type = document.getElementById("organizationType")?.value || "";
  if (!name) errors.push("Name is required.");
  if (!type) errors.push("Type is required.");
  return errors;
}

async function createOrganization(partOf) {
  clearModalValidationErrors();
  const errors = validateOrganizationForm();
  if (errors.length) return displayModalValidationError(errors);
  const organizationName =
    document.getElementById("organizationName").value || null;
  const organizationType = document.getElementById("organizationType").value;
  const organizationRecord = {
    name: organizationName,
    type: organizationType,
    partOf: partOf,
  };
  const response = await apiRequest(
    "POST",
    "organizations",
    organizationRecord
  );
  if (response.ok) await navReturnFromCrud();
}

async function updateOrganization(id) {
  clearModalValidationErrors();
  const errors = validateOrganizationForm();
  if (errors.length) return displayModalValidationError(errors);
  const organizationName =
    document.getElementById("organizationName").value || null;
  const organizationType = document.getElementById("organizationType").value;
  const organizationRecord = {
    name: organizationName,
    type: organizationType,
  };
  const response = await apiRequest(
    "PATCH",
    `organizations/${id}`,
    organizationRecord
  );
  if (response.ok) await navReturnFromCrud();
}

async function deleteOrganization(id) {
  const response = await apiRequest("DELETE", `organizations/${id}`);
  if (response.ok) await navReturnFromCrud();
}

async function addUserToOrganization(userEmail, organizationId, role) {
  clearModalValidationErrors();
  const email = (userEmail || "").trim();
  if (!email) {
    return displayModalValidationError(["User e-mail is required."]);
  }
  if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) {
    return displayModalValidationError([
      "User e-mail is not a valid e-mail address.",
    ]);
  }
  if (!organizationId) return;
  const userRecordResponse = await apiRequest("GET", "users/search_by_email", {
    email: email,
  });
  const userRecordPaginated = await userRecordResponse.json();
  if (userRecordPaginated.id === undefined) {
    return displayModalValidationError(["No User with this e-mail exists."]);
  }
  if (userRecordPaginated.patient) {
    return displayModalValidationError([
      `${email} is a patient account. Only practitioner accounts can be added to an organization. The Manager/Member/Viewer choice sets that practitioner's role.`,
    ]);
  }
  const response = await apiRequest(
    "POST",
    `organizations/${organizationId}/user`,
    {
      jheUserId: userRecordPaginated.id,
      organizationPartitionerRole: role,
    }
  );
  if (response.ok) navReloadModal();
}

async function removeUserFromOrganization(userId, organizationId) {
  if (!userId || !organizationId) return;
  const response = await apiRequest(
    "DELETE",
    `organizations/${organizationId}/remove_user`,
    {
      jheUserId: userId,
    }
  );
  if (response.ok) navReloadModal();
}

// ────────────────────────────────────────────────────
// Practitioners
// ────────────────────────────────────────────────────

async function renderPractitioners(queryParams) {

  const content = Handlebars.compile(
    document.getElementById("t-practitioners").innerHTML
  );

  let practitionersPaginated, practitionerRecord;

  const pageSize = parseInt(queryParams.pageSize) || 20;
  const page = parseInt(queryParams.page) || 1;

  const practitionersParams = {
    page: page,
    pageSize: pageSize,
  };

  const practitionersResponse = await apiRequest("GET", "practitioners", practitionersParams);
  practitionersPaginated = await practitionersResponse.json();

  // SJ: Why is this necessary? It's used in patients as well
  if (
    practitionersPaginated.results &&
    practitionersPaginated.results.length > pageSize
  ) {
    practitionersPaginated.results = practitionersPaginated.results.slice(0, pageSize);
  }

  // if the batch url has been reloaded and there are no longer any selected practitioners
  if(queryParams.batch && !store.practitionerIdsForBatchAction){
    nav("practitioners", {});
    return;
  }

  if (queryParams.read || queryParams.update || ( queryParams.delete && !queryParams.batch)) {
    const practitionerRecordResponse = await apiRequest(
      "GET",
      `practitioners/${queryParams.id}`
    );
    practitionerRecord = await practitionerRecordResponse.json();
  }

  Handlebars.registerHelper("eq", function (v1, v2) {
    return v1 === v2;
  });

  Handlebars.registerPartial(
    "crudButton",
    document.getElementById("t-crudButton").innerHTML
  );

  const renderParams = {
    ...queryParams,
    practitioners: practitionersPaginated?.results,
    practitionerRecord: practitionerRecord,
    page: page,
    pageSize: pageSize,
    totalPages: Math.ceil(practitionersPaginated.count / pageSize),
    pageSizes: [20, 100, 500, 1000],
    canManagePractitioners: true,
    selectedPractitionerIds: store.practitionerIdsForBatchAction,
    selectedCount: store.practitionerIdsForBatchAction?.length,
  };

  return content(renderParams);
}

async function selectPractitionerIdsForBatchAction() {
  const selectedRecordIds = getSelectedRecordIds(".practitioner-checkbox");
  if (selectedRecordIds.length == 0) {
    displayPageNotice("Please select one or more Practitioners.");
    return;
  }
  clearPageNotice();
  delete store.practitionerIdsForBatchAction;
  store.practitionerIdsForBatchAction = selectedRecordIds;
  nav("practitioners", { delete: true, batch: true });
}

async function updatePractitioner(id) {
  clearModalValidationErrors();
  const errors = validatePractitionerForm({ checkEmail: false });
  if (errors.length) return displayModalValidationError(errors);
  const practitionerRecord = {
    nameFamily: document.getElementById("practitionerFamilyName").value || null,
    nameGiven: document.getElementById("practitionerGivenName").value || null,
  };
  let response = await apiRequest(
    "PATCH",
    `practitioners/${id}?organizationId=${
      document.getElementById("organizationForPractitioners")?.value
    }`,
    practitionerRecord
  );
  if (response.ok && document.getElementById("addOrganizationId")) {
    response = await apiRequest(
      "PATCH",
      `practitioners/${id}/global_add_organization?organizationId=${
        document.getElementById("addOrganizationId").value
      }`
    );
  }
  if (response.ok) await navReturnFromCrud();
}

async function deletePractitioner(id, batch) {
  let deleteList = []
  if (batch && store.practitionerIdsForBatchAction) {
    deleteList = store.practitionerIdsForBatchAction;
  } else {
    deleteList = [id];
  }
  for(const id of deleteList){
    await apiRequest(
      "DELETE",
      `practitioners/${id}`
    )
  }
  await navReturnFromCrud();
}

function validatePractitionerForm({ checkEmail } = {}) {
  const errors = [];
  if (checkEmail) {
    const email =
      document.getElementById("practitionerTelecomEmail")?.value?.trim() || "";
    if (!email) {
      errors.push("Practitioner e-mail is required.");
    } else if (!isValidPatientEmail(email)) {
      errors.push("Practitioner e-mail is not a valid e-mail address.");
    }
  }
  const family =
    document.getElementById("practitionerFamilyName")?.value?.trim() || "";
  const given =
    document.getElementById("practitionerGivenName")?.value?.trim() || "";
  if (!family) errors.push("Family name is required.");
  if (!given) errors.push("Given name is required.");
  return errors;
}

async function createPractitioner() {
  clearModalValidationErrors();
  const errors = validatePractitionerForm({ checkEmail: true });
  if (errors.length) return displayModalValidationError(errors);
  const practitionerRecord = {
    telecomEmail: document.getElementById("practitionerTelecomEmail").value.trim(),
    nameFamily: document.getElementById("practitionerFamilyName").value || null,
    nameGiven: document.getElementById("practitionerGivenName").value || null,
  };
  const response = await apiRequest("POST", `practitioners`, practitionerRecord);
  if (response.ok) await navReturnFromCrud();
}


// ────────────────────────────────────────────────────
// Patients
// ────────────────────────────────────────────────────

async function renderPatients(queryParams) {
  const organizationsResponse = await apiRequest("GET", "users/organizations");
  const organizations = await organizationsResponse.json();

  if (organizations.length == 0) {
    return pageNoticeMarkup("This user does not belong to any Organization.");
  }

  // If no org is selected, lets check what they were last using in the profile,
  // otherwise default to the first organization in the list
  if (!queryParams.organizationId) {
    const currentOrganizationId = (await getUserProfile()).settings
      ?.currentOrganizationId;
    if (currentOrganizationId) {
      console.log(
        "Setting currentOrganizationId from user profile settings: ",
        currentOrganizationId,
      );
      queryParams.organizationId = currentOrganizationId;
    } else {
      queryParams.organizationId = organizations[0].id;
    }
  }
  let selectedOrganization;
  const organizationForPatientsSelect = organizations.map((organization) => {
    if (organization.id === parseInt(queryParams.organizationId)) {
      organization.selected = true;
      selectedOrganization = organization;
    } else {
      organization.selected = false;
    }
    return organization;
  });

  const studiesResponse = await apiRequest("GET", "studies", {
    organizationId: queryParams.organizationId,
  });
  const studies = await studiesResponse.json();

  // Restore the last-used study from settings when arriving without an explicit studyId
  // (e.g. navigating here from another route). If studyId is present as a key — even as
  // null, which "All Studies" passes — skip restoration so the user's choice is honoured.
  const currentStudyId = (await getUserProfile()).settings?.currentStudyId;
  if (currentStudyId && !("studyId" in queryParams)) {
    queryParams.studyId = currentStudyId;
  }

  const selectedStudyId = queryParams.studyId ? parseInt(queryParams.studyId) : null;
  const studyForPatientsSelect = studies.results.map((study) => {
    const studyIsSelected = selectedStudyId !== null && study.id === selectedStudyId;
    study.selected = studyIsSelected;
    return study;
  });

  const content = Handlebars.compile(
    document.getElementById("t-patients").innerHTML,
  );

  let patientsPaginated,
    patientRecord,
    studiesPendingConsent,
    studiesConsented,
    consolidatedClients,
    fhirSources;

  const pageSize = parseInt(queryParams.pageSize) || 20;
  const page = parseInt(queryParams.page) || 1;

  const patientsParams = {
    organizationId: queryParams.organizationId,
    page: page,
    pageSize: pageSize,
  };

  if (queryParams.studyId) {
    patientsParams["studyId"] = queryParams.studyId;
  }

  const patientsResponse = await apiRequest("GET", "patients", patientsParams);
  patientsPaginated = await patientsResponse.json();

  if (
    patientsPaginated.results &&
    patientsPaginated.results.length > pageSize
  ) {
    patientsPaginated.results = patientsPaginated.results.slice(0, pageSize);
  }

  if (queryParams.read || queryParams.update || queryParams.delete) {
    const patientRecordResponse = await apiRequest(
      "GET",
      `patients/${queryParams.id}`,
    );
    patientRecord = await patientRecordResponse.json();

    if (queryParams.read) {
      const patientRecordConsentsResponse = await apiRequest(
        "GET",
        `patients/${queryParams.id}/consents`,
      );
      patientRecordConsents = await patientRecordConsentsResponse.json();
      studiesPendingConsent = patientRecordConsents.studiesPendingConsent;
      studiesConsented = patientRecordConsents.studies;

      const patientRecordConsolidatedClientsResponse = await apiRequest(
        "GET",
        `patients/${queryParams.id}/consolidated_clients`,
      );
      consolidatedClients = (await patientRecordConsolidatedClientsResponse.json()).map((client) => ({
        ...client,
        patientInvitations: client.patientInvitations.map((inv) => ({
          ...inv,
          lastUpdatedFull: inv.lastUpdated,
          lastUpdated: inv.lastUpdated.slice(0, 10),
          status: inv.status.charAt(0).toUpperCase() + inv.status.slice(1),
        })),
      }));

      const fhirSourcesResponse = await apiRequest(
        "GET",
        `patients/${queryParams.id}/fhir_sources`,
      );
      // The label is cut to fit a list line; the full last-updated time goes in the hover title.
      fhirSources = (await fhirSourcesResponse.json()).map((source) => ({
        ...source,
        labelTruncated: source.label.length > 50 ? source.label.slice(0, 50) + "..." : source.label,
      }));
    }
  } else if (queryParams.create && queryParams.lookedUpEmail) {
    patientRecord = {
      telecomEmail: queryParams.lookedUpEmail,
    };
  }

  Handlebars.registerPartial(
    "crudButton",
    document.getElementById("t-crudButton").innerHTML,
  );

  Handlebars.registerHelper("eq", function (v1, v2) {
    return v1 === v2;
  });

  const canManagePatientsInOrg = await hasOrganizationPermission(
    selectedOrganization,
    queryParams.organizationId,
    "patient.manage_for_organization",
  );

  const renderParams = {
    ...queryParams,
    patients: patientsPaginated?.results,
    patientRecord: patientRecord,
    hidePatientDetails: queryParams.create && !queryParams.lookedUpEmail,
    page: page,
    pageSize: pageSize,
    totalPages: Math.ceil(patientsPaginated.count / pageSize),
    organizationForPatientsSelect: organizationForPatientsSelect,
    selectedOrganization: selectedOrganization,
    studyForPatientsSelect: studyForPatientsSelect,
    studiesPendingConsent: studiesPendingConsent,
    studiesConsented: studiesConsented,
    pageSizes: [20, 100, 500, 1000],
    canManagePatientsInOrg: canManagePatientsInOrg,
    consolidatedClients: consolidatedClients,
    fhirSources: fhirSources,
  };

  return content(renderParams);
}

async function globalLookupPatientByEmail(email, organizationId) {
  clearModalValidationErrors();
  const lookupEmail = (email || "").trim();
  if (!lookupEmail) {
    return displayModalValidationError(["Patient e-mail is required."]);
  }
  if (!isValidPatientEmail(lookupEmail)) {
    return displayModalValidationError([
      "Patient e-mail is not a valid e-mail address.",
    ]);
  }
  const patientRecordResponse = await apiRequest(
    "GET",
    `patients/global_lookup`,
    { email: lookupEmail }
  );
  const patientRecord = await patientRecordResponse.json();
  if (
    patientRecord &&
    patientRecord[0] &&
    patientRecord[0].organizations &&
    patientRecord[0].organizations.length > 0
  ) {
    const matchingOrganization = patientRecord[0].organizations.find(
      (org) => org.id === organizationId
    );
    if (matchingOrganization) {
      return displayModalValidationError([
        `Patient with E-mail ${lookupEmail} is already a member of ${matchingOrganization.name}`,
      ]);
    }
    await navReturnFromCrud();
    await nav("patients", {
      update: true,
      id: patientRecord[0].id,
      organizationId: organizationId,
      addOrganizationId: true,
    });
  } else {
    await navReturnFromCrud();
    await nav("patients", {
      create: true,
      organizationId: organizationId,
      lookedUpEmail: lookupEmail,
    });
  }
}

async function createPatient(organizationId) {
  clearModalValidationErrors();
  const errors = validatePatientForm({ checkEmail: true });
  if (errors.length) return displayModalValidationError(errors);
  const patientRecord = {
    organizationId: organizationId,
    identifiers: collectPatientIdentifiers(),
    nameFamily: document.getElementById("patientFamilyName").value || null,
    nameGiven: document.getElementById("patientGivenName").value || null,
    birthDate: document.getElementById("patientBirthDate").value || null,
    telecomEmail: document.getElementById("patientTelecomEmail").value || null,
    telecomPhone: document.getElementById("patientTelecomPhone").value || null,
  };
  const response = await apiRequest("POST", `patients`, patientRecord);
  if (response.ok) await navReturnFromCrud();
}

async function updatePatient(id) {
  clearModalValidationErrors();
  const errors = validatePatientForm({ checkEmail: false });
  if (errors.length) return displayModalValidationError(errors);
  const patientRecord = {
    identifiers: collectPatientIdentifiers(),
    nameFamily: document.getElementById("patientFamilyName").value || null,
    nameGiven: document.getElementById("patientGivenName").value || null,
    birthDate: document.getElementById("patientBirthDate").value || null,
    telecomPhone: document.getElementById("patientTelecomPhone").value || null,
  };
  let response = await apiRequest(
    "PATCH",
    `patients/${id}?organizationId=${
      document.getElementById("organizationForPatients")?.value
    }`,
    patientRecord
  );
  if (response.ok && document.getElementById("addOrganizationId")) {
    response = await apiRequest(
      "PATCH",
      `patients/${id}/global_add_organization?organizationId=${
        document.getElementById("addOrganizationId").value
      }`
    );
  }
  if (response.ok) await navReturnFromCrud();
}

async function deletePatient(id) {
  if (
    await apiRequest(
      "DELETE",
      `patients/${id}?organizationId=${
        document.getElementById("organizationForPatients")?.value
      }`
    )
  )
    await navReturnFromCrud();
}

function isValidPatientEmail(email) {
  return /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email);
}

// Permissive: digits plus + - ( ) . and spaces, at least 7 chars. Not E.164.
function isValidPatientPhone(phone) {
  return /^[0-9+\-() .]{7,}$/.test(phone);
}

function validatePatientForm({ checkEmail }) {
  const errors = [];
  if (checkEmail) {
    const email =
      document.getElementById("patientTelecomEmail")?.value?.trim() || "";
    if (!email) {
      errors.push("Patient e-mail is required.");
    } else if (!isValidPatientEmail(email)) {
      errors.push("Patient e-mail is not a valid e-mail address.");
    }
  }
  const phone =
    document.getElementById("patientTelecomPhone")?.value?.trim() || "";
  if (phone && !isValidPatientPhone(phone)) {
    errors.push("Cell must be a valid phone number.");
  }
  const rows = document.querySelectorAll(
    "#patientIdentifiersContainer .patient-identifier-row"
  );
  let halfFilled = false;
  rows.forEach((row) => {
    const system = row
      .querySelector(".patient-identifier-system")
      ?.value?.trim();
    const value = row
      .querySelector(".patient-identifier-value")
      ?.value?.trim();
    if (!!system !== !!value) halfFilled = true;
  });
  if (halfFilled) {
    errors.push("Each external identifier needs both a System and a Value.");
  }
  return errors;
}

function collectPatientIdentifiers() {
  const rows = document.querySelectorAll(
    "#patientIdentifiersContainer .patient-identifier-row"
  );
  const identifiers = [];
  rows.forEach((row) => {
    const system = row.querySelector(".patient-identifier-system")?.value?.trim();
    const value = row.querySelector(".patient-identifier-value")?.value?.trim();
    if (system && value) identifiers.push({ system, value });
  });
  return identifiers;
}

// Expose patient-form validation helpers for Jest (see GH #571), mirroring the
// window pattern in oidc.js. Browser runtime is unchanged.
if (typeof window !== "undefined") {
  window.isValidPatientEmail = isValidPatientEmail;
  window.isValidPatientPhone = isValidPatientPhone;
  window.validatePatientForm = validatePatientForm;
  window.collectPatientIdentifiers = collectPatientIdentifiers;
  window.validatePractitionerForm = validatePractitionerForm;
}

function renderPatientAddIdentifierInput() {
  const container = document.getElementById("patientIdentifiersContainer");
  if (!container) return;

  const template = Handlebars.compile(`
    <div class="patient-identifier-row d-flex gap-2 mb-2">
      <input type="text" class="form-control patient-identifier-system" placeholder="System" />
      <input type="text" class="form-control patient-identifier-value" placeholder="Value" />
      <button type="button" class="btn btn-outline-danger" onclick="renderPatientRemoveIdentifierInput(this)">
        <i class="bi bi-trash"></i>
      </button>
    </div>
  `);

  container.insertAdjacentHTML("beforeend", template({}));
}

function renderPatientRemoveIdentifierInput(target) {
  if (typeof target === "number") {
    const rows = document.querySelectorAll(
      "#patientIdentifiersContainer .patient-identifier-row"
    );
    if (rows[target]) rows[target].remove();
    return;
  }
  if (target && target.closest) {
    const row = target.closest(".patient-identifier-row");
    if (row) row.remove();
  }
}

async function getInvitationLink(patientId, clientId, sendEmail) {
  const invitationLinkResponse = await apiRequest(
    "POST",
    "invitation",
    { patient_id: patientId, client_id: clientId, send_email: sendEmail }
  );
  const invitationLink = await invitationLinkResponse.json();
  document.getElementById(`invitationLink-${clientId}`).value =
    invitationLink["invitationLink"];
  document.getElementById(`copyInvitationLink-${clientId}`).disabled = false;
}

// ────────────────────────────────────────────────────
// Studies
// ────────────────────────────────────────────────────

async function renderStudies(queryParams) {
  const content = Handlebars.compile(
    document.getElementById("t-studies").innerHTML
  );

  const organizationsResponse = await apiRequest("GET", "users/organizations");
  const organizations = await organizationsResponse.json();

  if (organizations.length == 0) {
    return pageNoticeMarkup("This user does not belong to any Organization.");
  }

  // If no org is selected, lets check what they were last using in the profile,
  // otherwise default to the first organization in the list
  if (!queryParams.organizationId) {
    const currentOrganizationId = (await getUserProfile()).settings?.currentOrganizationId
    if(currentOrganizationId){
      console.log("Setting currentOrganizationId from user profile settings: ", currentOrganizationId)
      queryParams.organizationId = currentOrganizationId;
    } else {
      queryParams.organizationId = organizations[0].id;
    }
  }
  let selectedOrganization;
  const organizationForStudiesSelect = organizations.map((organization) => {
    if (organization.id === parseInt(queryParams.organizationId)) {
      organization.selected = true;
      selectedOrganization = organization;
    } else {
      organization.selected = false;
    }
    return organization;
  });

  const studiesResponse = await apiRequest("GET", "studies", {
    organizationId: queryParams.organizationId,
  });

  const studiesPaginated = await studiesResponse.json();

  let studyRecord, allClients, allDataSources, allScopes;

  if (queryParams.create) {
    studyRecord = {
      organization: {
        id: queryParams.organizationId,
        name: queryParams.organizationName,
      },
    };
  } else if (queryParams.read || queryParams.update || queryParams.delete) {
    const studyRecordResponse = await apiRequest(
      "GET",
      `studies/${queryParams.id}`
    );
    studyRecord = await studyRecordResponse.json();

    if (studyRecord.iconUrl) {
      setTimeout(() => {
        const iconUrlInput = document.getElementById("studyIconUrl");
        if (iconUrlInput) {
          iconUrlInput.value = studyRecord.iconUrl;
          previewIcon(iconUrlInput);
        }
      }, 800);
    }

    if (queryParams.read) {

      // ---- Clients ----
      const studyClientsResponse = await apiRequest(
        "GET",
        `studies/${queryParams.id}/clients`
      );
      studyRecord.clients = await studyClientsResponse.json();

      const allClientsResponse = await apiRequest("GET", `clients`);
      allClients = await allClientsResponse.json();

      // filter out the data sources that have already been added
      const clientIds = studyRecord.clients.map((s) => s.id);
      allClients.results = allClients.results.filter(
        (client) => clientIds.indexOf(client.id) == -1
      );


      const studyDataSourcesResponse = await apiRequest(
        "GET",
        `studies/${queryParams.id}/data_sources`
      );
      studyRecord.dataSources = await studyDataSourcesResponse.json();

      const allDataSourcesResponse = await apiRequest("GET", `data_sources`);
      allDataSources = await allDataSourcesResponse.json();

      // filter out the data sources that have already been added
      const dataSourceIds = studyRecord.dataSources.map((s) => s.id);
      allDataSources.results = allDataSources.results.filter(
        (dataSource) => dataSourceIds.indexOf(dataSource.id) == -1
      );

      const studyScopesRequestedResponse = await apiRequest(
        "GET",
        `studies/${queryParams.id}/scope_requests`
      );
      studyRecord.scopesRequested = await studyScopesRequestedResponse.json();

      const allScopesResponse = await apiRequest(
        "GET",
        `data_sources/all_scopes`
      );
      allScopes = await allScopesResponse.json();

      // filter out the scopes that have already been requested
      const scopesRequestedIds = studyRecord.scopesRequested.map(
        (s) => s.scopeCode.id
      );
      allScopes = allScopes.filter(
        (scope) => scopesRequestedIds.indexOf(scope.id) == -1
      );
    }
  }

  Handlebars.registerPartial(
    "crudButton",
    document.getElementById("t-crudButton").innerHTML
  );

  const canManagePractitionersInOrg = await hasOrganizationPermission(
    selectedOrganization,
    queryParams.organizationId,
    "study.manage_for_organization"
  );

  const renderParams = {
    ...queryParams,
    studies: studiesPaginated?.results,
    studyRecord: studyRecord,
    allScopes: allScopes ?? null,
    allClients: allClients?.results ?? null,
    allDataSources: allDataSources?.results ?? null,
    patientCount: store.addPatientIdsToStudy
      ? store.addPatientIdsToStudy.length
      : null,
    organizationForStudiesSelect: organizationForStudiesSelect,
    manageForPractitioners: canManagePractitionersInOrg,
  };

  return content(renderParams);
}

async function createStudyFromOrganization(organizationId, organizationName) {
  if (crudModal._isShown) crudModal.hide();
  nav("studies", {
    create: true,
    organizationId: organizationId,
    organizationName: organizationName,
  });
}

function validateStudyForm() {
  const errors = [];
  const name = document.getElementById("studyName")?.value?.trim() || "";
  const description =
    document.getElementById("studyDescription")?.value?.trim() || "";
  if (!name) errors.push("Name is required.");
  if (!description) errors.push("Description is required.");
  return errors;
}

async function createStudy() {
  clearModalValidationErrors();
  const errors = validateStudyForm();
  if (errors.length) return displayModalValidationError(errors);
  const studyRecord = {
    name: document.getElementById("studyName").value || null,
    description: document.getElementById("studyDescription").value || null,
    organization: parseInt(
      document.getElementById("studyOrganizationId").value
    ),
    iconUrl: document.getElementById("studyIconUrl").value || null,
  };
  const response = await apiRequest("POST", `studies`, studyRecord);
  if (response.ok) await navReturnFromCrud();
}

async function updateStudy(id) {
  clearModalValidationErrors();
  const errors = validateStudyForm();
  if (errors.length) return displayModalValidationError(errors);
  const studyRecord = {
    name: document.getElementById("studyName").value || null,
    description: document.getElementById("studyDescription").value || null,
    iconUrl: document.getElementById("studyIconUrl").value || null,
  };
  const response = await apiRequest("PATCH", `studies/${id}`, studyRecord);
  if (response.ok) await navReturnFromCrud();
}

function getSelectedRecordIds(selector) {
  const selected = [];
  document.querySelectorAll(selector).forEach((checkbox) => {
    if (checkbox.checked) {
      selected.push(parseInt(checkbox.value));
    }
  });
  return selected;
}

async function selectPatientsForStudy(organizationId) {
  const selectedRecordIds = getSelectedRecordIds(".patient-checkbox");
  if (selectedRecordIds.length == 0) {
    displayPageNotice("Please select one or more Patients to add to the Study.");
    return;
  }
  clearPageNotice();
  delete store.addPatientIdsToStudy;
  store.addPatientIdsToStudy = selectedRecordIds;
  nav("studies", { organizationId: organizationId, addPatients: true });
}

async function addPatientsToStudy(studyId, organizationId) {
  const patientUserIdsRecord = {
    patientIds: store.addPatientIdsToStudy,
  };
  const response = await apiRequest(
    "POST",
    `studies/${studyId}/patients`,
    patientUserIdsRecord
  );
  if (response.ok)
    nav("patients", { studyId: studyId, organizationId: organizationId });
}

async function removeSelectedPatientsFromStudy(studyId) {
  const selectedRecordIds = getSelectedRecordIds(".patient-checkbox");
  if (selectedRecordIds.length == 0) {
    displayPageNotice(
      `Please select one or more Patients to remove from Study ${studyId}`
    );
    return;
  }
  clearPageNotice();
  removePatientsFromStudy(selectedRecordIds, studyId);
}

async function removePatientsFromStudy(patientIds, studyId) {
  if (!patientIds || !studyId) return;
  const response = await apiRequest("DELETE", `studies/${studyId}/patients`, {
    patientIds: patientIds,
  });
  if (response.ok) navReload();
}

async function addScopeRequestToStudy(scopeCodeId, studyId) {
  if (!scopeCodeId || !studyId) return;
  const response = await apiRequest(
    "POST",
    `studies/${studyId}/scope_requests`,
    {
      scopeCodeId: scopeCodeId,
    }
  );
  if (response.ok) navReload();
}

async function removeScopeRequestFromStudy(scopeCodeId, studyId) {
  if (!scopeCodeId || !studyId) return;
  const response = await apiRequest(
    "DELETE",
    `studies/${studyId}/scope_requests`,
    {
      scopeCodeId: scopeCodeId,
    }
  );
  if (response.ok) navReload();
}

async function addClientToStudy(clientId, studyId) {
  if (!clientId || !studyId) return;
  const response = await apiRequest("POST", `studies/${studyId}/clients`, {
    clientId: clientId,
  });
  if (response.ok) navReload();
}

async function removeClientFromStudy(clientId, studyId) {
  if (!clientId || !studyId) return;
  const response = await apiRequest(
    "DELETE",
    `studies/${studyId}/clients`,
    {
      clientId: clientId,
    }
  );
  if (response.ok) navReload();
}

async function addDataSourceToStudy(dataSourceId, studyId) {
  if (!dataSourceId || !studyId) return;
  const response = await apiRequest("POST", `studies/${studyId}/data_sources`, {
    dataSourceId: dataSourceId,
  });
  if (response.ok) navReload();
}

async function removeDataSourceFromStudy(dataSourceId, studyId) {
  if (!dataSourceId || !studyId) return;
  const response = await apiRequest(
    "DELETE",
    `studies/${studyId}/data_sources`,
    {
      dataSourceId: dataSourceId,
    }
  );
  if (response.ok) navReload();
}

async function deleteStudy(id) {
  response = await apiRequest("DELETE", `studies/${id}`);
  if (response.ok) await navReturnFromCrud();
}

// ────────────────────────────────────────────────────
// Observations
// ────────────────────────────────────────────────────

async function renderObservations(queryParams) {
  const organizationsResponse = await apiRequest("GET", "users/organizations");
  const organizations = await organizationsResponse.json();

  if (organizations.length == 0) {
    return pageNoticeMarkup("This user does not belong to any Organization.");
  }

  // If no org is selected, lets check what they were last using in the profile,
  // otherwise default to the first organization in the list
  if (!queryParams.organizationId) {
    const currentOrganizationId = (await getUserProfile()).settings
      ?.currentOrganizationId;
    if (currentOrganizationId) {
      console.log(
        "Setting currentOrganizationId from user profile settings: ",
        currentOrganizationId,
      );
      queryParams.organizationId = currentOrganizationId;
    } else {
      queryParams.organizationId = organizations[0].id;
    }
  }
  let selectedOrganization;
  const organizationForObservationsSelect = organizations.map(
    (organization) => {
      if (organization.id === parseInt(queryParams.organizationId)) {
        organization.selected = true;
        selectedOrganization = organization;
      } else {
        organization.selected = false;
      }
      return organization;
    },
  );

  const studiesResponse = await apiRequest("GET", "studies", {
    organizationId: queryParams.organizationId,
  });
  const studies = await studiesResponse.json();

  // Restore the last-used study from settings when arriving without an explicit studyId
  // (e.g. navigating here from another route). If studyId is present as a key — even as
  // null, which "All Studies" passes — skip restoration so the user's choice is honoured.
  const currentStudyId = (await getUserProfile()).settings?.currentStudyId;
  if (currentStudyId && !("studyId" in queryParams)) {
    queryParams.studyId = currentStudyId;
  }

  const selectedStudyId = queryParams.studyId
    ? parseInt(queryParams.studyId)
    : null;
  const studyForObservationsSelect = studies.results.map((study) => {
    const studyIsSelected =
      selectedStudyId !== null && study.id === selectedStudyId;
    study.selected = studyIsSelected;
    return study;
  });

  const content = Handlebars.compile(
    document.getElementById("t-observations").innerHTML,
  );

  // Parse the page and pageSize from queryParams
  const pageParsed = parseInt(queryParams.page) || 1;
  const pageSizeParsed = parseInt(queryParams.pageSize) || 20;

  // Use isNaN to check for invalid numbers, and default to null (or any safe value)
  const observationParams = {
    organizationId: queryParams.organizationId,
    page: isNaN(pageParsed) ? null : pageParsed,
    pageSize: isNaN(pageSizeParsed) ? null : pageSizeParsed,
  };

  if (queryParams.studyId) {
    observationParams["studyId"] = queryParams.studyId;
  }

  const observationsResponse = await apiRequest(
    "GET",
    "observations",
    observationParams,
  );

  const observationsPaginated = await observationsResponse.json();

  const currentPageSize = isNaN(pageSizeParsed) ? 20 : pageSizeParsed;
  if (
    observationsPaginated.results &&
    observationsPaginated.results.length > currentPageSize
  ) {
    observationsPaginated.results = observationsPaginated.results.slice(
      0,
      currentPageSize,
    );
  }

  observationsPaginated.results = observationsPaginated.results.map(
    (observation) => {
      observation.omhData = JSON.stringify(
        observation.omhData,
        null,
        2,
      );
      return observation;
    },
  );

  let observationRecord;

  Handlebars.registerPartial(
    "crudButton",
    document.getElementById("t-crudButton").innerHTML,
  );

  Handlebars.registerHelper("eq", function (v1, v2) {
    return v1 === v2;
  });

  const renderParams = {
    ...queryParams,
    observations: observationsPaginated.results,
    observationRecord: observationRecord,
    page: isNaN(pageParsed) ? 1 : pageParsed,
    pageSize: isNaN(pageSizeParsed) ? 20 : pageSizeParsed,
    totalPages: Math.ceil(
      observationsPaginated.count /
        (isNaN(pageSizeParsed) ? 20 : pageSizeParsed),
    ),
    organizationForObservationsSelect: organizationForObservationsSelect,
    studyForObservationsSelect: studyForObservationsSelect,
    pageSizes: [20, 100, 500, 1000],
  };

  return content(renderParams);
}

// ────────────────────────────────────────────────────
// FHIR Resources
// ────────────────────────────────────────────────────

// Mirrors JHE_EXTENSION_BASE (core/models/fhir_aux_resource.py).
const JHE_EXTENSION_BASE = "https://jupyterhealth.org/fhir/StructureDefinition";

function jheExtension(resource, name) {
  return (resource.extension || []).find(
    (e) => e.url === `${JHE_EXTENSION_BASE}/${name}`,
  );
}

// The patient's full name, read from the JHE provenance extension the server stamps on every
// stored aux resource (see apply_jhe_extensions in core/models/fhir_aux_resource.py).
function fhirPatientName(resource) {
  return jheExtension(resource, "patient-full-name")?.valueString || "";
}

// The Patient column label: the patient's name followed by the JHE Patient ID, both read from
// the provenance extensions the server stamps on stored aux resources. Mapped (JHE-native) rows
// carry no such extensions and are shown without ids. The JHE User ID is not shown here: it is
// not in the FHIR body, and reaching it would mean joining it into a FHIR response.
function fhirPatientLabel(resource) {
  const name = fhirPatientName(resource);
  const patientId = jheExtension(resource, "patient-id")?.valueInteger;
  return patientId ? `${name} (Patient ID: ${patientId})`.trim() : name;
}

async function renderFhir(queryParams) {
  const organizationsResponse = await apiRequest("GET", "users/organizations");
  const organizations = await organizationsResponse.json();

  if (organizations.length == 0) {
    return pageNoticeMarkup("This user does not belong to any Organization.");
  }

  // On this route every URL param is either a FHIR search param sent verbatim to the server
  // (_source:below, patient, _page, _count) or a JHE system param marked with a leading "~"
  // so it is obviously not FHIR (~organizationId, ~studyId, ~resource). The address bar
  // therefore reads as the query being run — see the fhirQuery assembly below for the
  // translation of the two context filters.
  const RESOURCE_PARAM = "~resource";
  const ORGANIZATION_PARAM = "~organizationId";
  const STUDY_PARAM = "~studyId";

  // Every control on this page is restored from the practitioner's saved settings when the URL
  // does not already name it (see Practitioner.remember_settings, written by the FHIR search).
  // A control that IS named in queryParams — even as null, which a cleared control passes — is
  // the user's live choice and is never overridden.
  const profileSettings = (await getUserProfile()).settings ?? {};

  // If no org is selected, lets check what they were last using in the profile,
  // otherwise default to the first organization in the list
  if (!queryParams[ORGANIZATION_PARAM]) {
    const currentOrganizationId = profileSettings.currentOrganizationId;
    if (currentOrganizationId) {
      console.log(
        "Setting currentOrganizationId from user profile settings: ",
        currentOrganizationId,
      );
      queryParams[ORGANIZATION_PARAM] = currentOrganizationId;
    } else {
      queryParams[ORGANIZATION_PARAM] = organizations[0].id;
    }
  }
  let selectedOrganization;
  const organizationForFhirSelect = organizations.map((organization) => {
    if (organization.id === parseInt(queryParams[ORGANIZATION_PARAM])) {
      organization.selected = true;
      selectedOrganization = organization;
    } else {
      organization.selected = false;
    }
    return organization;
  });

  const studiesResponse = await apiRequest("GET", "studies", {
    organizationId: queryParams[ORGANIZATION_PARAM],
  });
  const studies = await studiesResponse.json();

  // Restore the last-used study from settings when arriving without an explicit ~studyId
  // (e.g. navigating here from another route). If ~studyId is present as a key — even as
  // null, which "All Studies" passes — skip restoration so the user's choice is honoured.
  if (profileSettings.currentStudyId && !(STUDY_PARAM in queryParams)) {
    queryParams[STUDY_PARAM] = profileSettings.currentStudyId;
  }

  const selectedStudyId = queryParams[STUDY_PARAM]
    ? parseInt(queryParams[STUDY_PARAM])
    : null;
  const studyForFhirSelect = studies.results.map((study) => {
    const studyIsSelected =
      selectedStudyId !== null && study.id === selectedStudyId;
    study.selected = studyIsSelected;
    return study;
  });

  // The three FHIR-browser controls, restored the same way (current_fhir_resource,
  // current_fhir_source, current_fhir_jhe_patient_id — camelCased by the profile serializer).
  if (profileSettings.currentFhirResource && !(RESOURCE_PARAM in queryParams)) {
    queryParams[RESOURCE_PARAM] = profileSettings.currentFhirResource;
  }

  // Store selection is its own control, not a compound of the Resource dropdown. Every
  // imported (aux-store) row carries meta.source = <JHE_FHIR_SOURCE_BASE>/<id>, so the FHIR
  // `_source:below` prefix search selects all of them at once; sending no _source at all
  // selects the JHE-native store. A search hits exactly ONE store (core/views/fhir.py), which
  // is why the two are offered as a choice rather than merged.
  // IMPORTED_SOURCE_PREFIX mirrors JHE_FHIR_SOURCE_BASE (core/models/fhir_aux_resource.py);
  // the server rstrips the trailing slash.
  const SOURCE_PARAM = "_source:below";
  const IMPORTED_SOURCE_PREFIX = "https://jupyterhealth.org/fhir/fhir-source/";
  const SOURCE_OPTIONS = [
    { value: "", name: "None (JHE System Data)" },
    { value: IMPORTED_SOURCE_PREFIX, name: "External" },
  ];

  // The resource is the FHIR path segment. Materialize the default into queryParams (as the
  // organization filter above does) so the URL always spells the type actually requested.
  const selectedResource = queryParams[RESOURCE_PARAM] || CONSTANTS.FHIR_RESOURCES[0];
  queryParams[RESOURCE_PARAM] = selectedResource;
  const resourceForFhirSelect = CONSTANTS.FHIR_RESOURCES.map((resource) => ({
    name: resource,
    selected: resource === selectedResource,
  }));

  // Only the two offered values are honoured — anything else in the URL is normalized away so
  // the address bar always spells the query actually sent. Every resource type, Observation
  // included, is free to select either store: the JHE-native OMH Observations are rendered as
  // FHIR here, which /observations (their OMH form) does not do.
  if (profileSettings.currentFhirSource && !(SOURCE_PARAM in queryParams)) {
    queryParams[SOURCE_PARAM] = profileSettings.currentFhirSource;
  }
  if (queryParams[SOURCE_PARAM] !== IMPORTED_SOURCE_PREFIX) delete queryParams[SOURCE_PARAM];
  const selectedSource = queryParams[SOURCE_PARAM] || "";
  const sourceForFhirSelect = SOURCE_OPTIONS.map((option) => ({
    ...option,
    selected: option.value === selectedSource,
  }));

  // The JHE patient id — the same integer an aux body carries as the
  // .../StructureDefinition/patient-id extension's valueInteger. `patient` is the canonical
  // FHIR search param for it, resolves in both stores, and is authorized server-side.
  if (profileSettings.currentFhirJhePatientId && !("patient" in queryParams)) {
    queryParams.patient = profileSettings.currentFhirJhePatientId;
  }
  const patientIdFilter = (queryParams.patient || "").toString().trim();
  if (patientIdFilter) queryParams.patient = patientIdFilter;
  else delete queryParams.patient;

  const content = Handlebars.compile(
    document.getElementById("t-fhir").innerHTML,
  );

  // The pagination params are already spelled as FHIR (_page/_count) in the URL.
  const page = parseInt(queryParams._page) || 1;
  const count = parseInt(queryParams._count) || 20;

  // The FHIR search. Every URL param that is NOT a JHE system param (the "~" prefix) is a FHIR
  // search param and goes through verbatim — so a filter typed straight into the address bar
  // (say &category=laboratory) reaches the server and narrows the search even though no control
  // on this page produces it, and survives in the URL because the controls all rebuild their
  // nav() params from the current ones. This page has no modal routes (create/read/update/
  // delete), so there is no non-FHIR param to sift out. _source:below and patient are already
  // normalized into queryParams above, so they are carried by this loop too.
  const fhirQuery = {};
  for (const [key, value] of Object.entries(queryParams)) {
    if (!key.startsWith("~") && value != null && value !== "") {
      fhirQuery[key] = value;
    }
  }

  // The controls that own a param have the last word: the two JHE context filters translate to
  // their FHIR spellings, and paging is the parsed/defaulted value rather than the raw text.
  fhirQuery["patient.organization"] = queryParams[ORGANIZATION_PARAM];
  fhirQuery._page = page;
  fhirQuery._count = count;

  if (queryParams[STUDY_PARAM]) {
    fhirQuery["patient._has:Group:member:_id"] = queryParams[STUDY_PARAM];
  }

  // The header opts this search into the server's sticky resource memory; searches without it
  // (MCP server, API scripts) never clobber the practitioner's browser selection.
  const fhirResponse = await apiRequest(
    "GET",
    `FHIR/R5/${selectedResource}`,
    fhirQuery,
    { "X-JHE-Remember-View": "1" },
    // The JHE Patient ID box is free text, so a practitioner can name a patient in another
    // organization (or one that does not exist). The server authorizes it as a targeted
    // resource and answers 403 OperationOutcome (authorize_practitioner_scope in
    // core/fhir/scope.py) -- correct for the API, but here it is a mistyped filter, not a
    // fault, so we handle it ourselves and render the table empty.
    { handledStatuses: [403] },
  );

  // An empty searchset stands in for any search we could not read: the 403 above, and the
  // undefined apiRequest returns once it has already raised a page-level alert (a 5xx). The
  // page still renders, so the controls stay usable and the offending id stays visible in the
  // box for the user to correct.
  const bundle =
    fhirResponse && fhirResponse.ok
      ? await fhirResponse.json()
      : { entry: [], total: 0 };

  const fhir = (bundle.entry || []).map((entry) => {
    const resource = entry.resource;
    return {
      id: resource.id,
      patientName: fhirPatientLabel(resource),
      fhirData: JSON.stringify(resource, null, 2),
    };
  });

  Handlebars.registerPartial(
    "crudButton",
    document.getElementById("t-crudButton").innerHTML,
  );

  Handlebars.registerHelper("eq", function (v1, v2) {
    return v1 === v2;
  });

  const renderParams = {
    ...queryParams,
    fhir: fhir,
    _page: page,
    _count: count,
    totalPages: Math.ceil(bundle.total / count),
    organizationForFhirSelect: organizationForFhirSelect,
    studyForFhirSelect: studyForFhirSelect,
    resourceForFhirSelect: resourceForFhirSelect,
    sourceForFhirSelect: sourceForFhirSelect,
    pageSizes: [20, 100, 500, 1000],
  };

  return content(renderParams);
}

// ────────────────────────────────────────────────────
// Clients
// ────────────────────────────────────────────────────

async function renderClients(queryParams) {
  const content = Handlebars.compile(
    document.getElementById("t-clients").innerHTML
  );

  const clientsResponse = await apiRequest("GET", "clients");
  const clientsPaginated = await clientsResponse.json();
  let clientRecord = {};
  let allDataSources;

  if (queryParams.read || queryParams.update || queryParams.delete) {
    const clientRecordResponse = await apiRequest(
      "GET",
      `clients/${queryParams.id}`
    );
    clientRecord = await clientRecordResponse.json();
  }

  if (queryParams.read) {
    const clientDataSourcesResponse = await apiRequest(
      "GET",
      `clients/${queryParams.id}/data_sources`
    );
    clientRecord.dataSources = await clientDataSourcesResponse.json();

    const allDataSourcesResponse = await apiRequest(
      "GET",
      `data_sources`
    );
    allDataSources = (await allDataSourcesResponse.json()).results;

    // filter out already added data sources
    const associatedDataSourceIds = clientRecord.dataSources.map(
      (ds) => ds.id
    );
    allDataSources = allDataSources.filter(
      (dataSource) => associatedDataSourceIds.indexOf(dataSource.id) == -1
    );
    console.log(allDataSources)
  }

  Handlebars.registerPartial(
    "crudButton",
    document.getElementById("t-crudButton").innerHTML
  );

  const renderParams = {
    ...queryParams,
    clients: clientsPaginated.results,
    clientRecord: clientRecord,
    allDataSources: allDataSources,
    canManageClients: await hasGlobalPermission("client.manage"),
  };

  return content(renderParams);
}

function validateClientForm() {
  const errors = [];
  const name = document.getElementById("clientName")?.value?.trim() || "";
  const clientId =
    document.getElementById("clientClientId")?.value?.trim() || "";
  const invitationUrl =
    document.getElementById("clientInvitationUrl")?.value?.trim() || "";
  if (!name) errors.push("Name is required.");
  if (!clientId) errors.push("Client ID is required.");
  if (!invitationUrl) {
    errors.push("Invitation URL is required.");
  } else if (!invitationUrl.includes("CODE")) {
    errors.push("Invitation URL must contain the CODE placeholder.");
  }
  return errors;
}

async function createClient() {
  clearModalValidationErrors();
  const errors = validateClientForm();
  if (errors.length) return displayModalValidationError(errors);
  const clientRecord = {
    name: document.getElementById("clientName").value,
    invitationUrl: document.getElementById("clientInvitationUrl").value,
    clientId: document.getElementById("clientClientId").value
  };
  if (await apiRequest("POST", `clients`, clientRecord))
    await navReturnFromCrud();
}

async function updateClient(id) {
  clearModalValidationErrors();
  const errors = validateClientForm();
  if (errors.length) return displayModalValidationError(errors);
  const clientRecord = {
    name: document.getElementById("clientName").value,
    invitationUrl: document.getElementById("clientInvitationUrl").value,
    clientId: document.getElementById("clientClientId").value,
  };
  const response = await apiRequest("PATCH", `clients/${id}`, clientRecord);
  if (response.ok) await navReturnFromCrud();
}

async function deleteClient(id) {
  if (await apiRequest("DELETE", `clients/${id}`)) await navReturnFromCrud();
}

function generateClientId(length = 40) {
  const alphabet =
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789";
  const alphabetLen = alphabet.length; // 62
  const out = [];
  const max = 256 - (256 % alphabetLen); // avoid modulo bias

  while (out.length < length) {
    const buf = new Uint8Array(length);
    crypto.getRandomValues(buf);

    for (let i = 0; i < buf.length && out.length < length; i++) {
      const x = buf[i];
      if (x < max) out.push(alphabet[x % alphabetLen]);
    }
  }
  return out.join("");
}

async function addDataSourceToClient(dataSourceId, clientId) {
  if (!dataSourceId || !clientId) return;
  const response = await apiRequest(
    "POST",
    `clients/${clientId}/data_sources`,
    {
      dataSourceId: dataSourceId,
    }
  );
  if (response.ok) navReload();
}

async function removeDataSourceFromClient(dataSourceId, clientId) {
  if (!dataSourceId || !clientId) return;
  const response = await apiRequest(
    "DELETE",
    `clients/${clientId}/data_sources`,
    {
      dataSourceId: dataSourceId,
    }
  );
  if (response.ok) navReload();
}

// ────────────────────────────────────────────────────
// Data Sources
// ────────────────────────────────────────────────────

async function renderDataSources(queryParams) {
  const content = Handlebars.compile(
    document.getElementById("t-data-sources").innerHTML
  );

  const dataSourcesResponse = await apiRequest("GET", "data_sources");
  const dataSourcesPaginated = await dataSourcesResponse.json();
  let dataSourceRecord = {};
  let allScopes;

  if (queryParams.read || queryParams.update || queryParams.delete) {
    const dataSourceRecordResponse = await apiRequest(
      "GET",
      `data_sources/${queryParams.id}`
    );
    dataSourceRecord = await dataSourceRecordResponse.json();
  }

  dataSourceRecord.typeSelect = buildSelectOptions(CONSTANTS.DATA_SOURCE_TYPES);

  if (queryParams.read) {
    const dataSourceSupportedScopesResponse = await apiRequest(
      "GET",
      `data_sources/${queryParams.id}/supported_scopes`
    );
    dataSourceRecord.supportedScopes =
      await dataSourceSupportedScopesResponse.json();

    const allScopesResponse = await apiRequest(
      "GET",
      `data_sources/all_scopes`
    );
    allScopes = await allScopesResponse.json();

    // filter out the scopes that have already been requested
    const scopesSupportedIds = dataSourceRecord.supportedScopes.map(
      (s) => s.scopeCode.id
    );
    allScopes = allScopes.filter(
      (scope) => scopesSupportedIds.indexOf(scope.id) == -1
    );
  }

  Handlebars.registerPartial(
    "crudButton",
    document.getElementById("t-crudButton").innerHTML
  );

  const renderParams = {
    ...queryParams,
    dataSources: dataSourcesPaginated.results,
    dataSourceRecord: dataSourceRecord,
    allScopes: allScopes,
    canManageDataSources: await hasGlobalPermission("data_source.manage"),
  };

  return content(renderParams);
}

function validateDataSourceForm() {
  const errors = [];
  const name = document.getElementById("dataSourceName")?.value?.trim() || "";
  const type = document.getElementById("dataSourceType")?.value?.trim() || "";
  if (!name) errors.push("Name is required.");
  if (!type) errors.push("Type is required.");
  return errors;
}

async function createDataSource() {
  clearModalValidationErrors();
  const errors = validateDataSourceForm();
  if (errors.length) return displayModalValidationError(errors);
  const dataSourceRecord = {
    name: document.getElementById("dataSourceName").value || null,
    type: document.getElementById("dataSourceType").value,
  };
  if (await apiRequest("POST", `data_sources`, dataSourceRecord))
    await navReturnFromCrud();
}

async function updateDataSource(id) {
  clearModalValidationErrors();
  const errors = validateDataSourceForm();
  if (errors.length) return displayModalValidationError(errors);
  const dataSourceRecord = {
    name: document.getElementById("dataSourceName").value || null,
    type: document.getElementById("dataSourceType").value || null,
  };
  const response = await apiRequest("PATCH", `data_sources/${id}`, dataSourceRecord);
  if (response.ok) await navReturnFromCrud();
}

async function deleteDataSource(id) {
  if (await apiRequest("DELETE", `data_sources/${id}`))
    await navReturnFromCrud();
}

async function addScopeToDataSource(scopeCodeId, dataSourceId) {
  if (!scopeCodeId || !dataSourceId) return;
  const response = await apiRequest(
    "POST",
    `data_sources/${dataSourceId}/supported_scopes`,
    {
      scopeCodeId: scopeCodeId,
    }
  );
  if (response.ok) navReload();
}

async function removeScopeFromDataSource(scopeCodeId, dataSourceId) {
  if (!scopeCodeId || !dataSourceId) return;
  const response = await apiRequest(
    "DELETE",
    `data_sources/${dataSourceId}/supported_scopes`,
    {
      scopeCodeId: scopeCodeId,
    }
  );
  if (response.ok) navReload();
}

// ────────────────────────────────────────────────────
// EHRs (EhrVendor; EhrBrand/EhrBrandLocation are read-only, nested for display)
// ────────────────────────────────────────────────────

// {token, label} per CONSTANTS.EHR_SUPPORTED_SCOPES entry, checked when it appears in the
// vendor's space-delimited supportedScopes string.
function buildEhrVendorScopeOptions(selectedString) {
  const selected = (selectedString || "").split(/\s+/).filter(Boolean);
  return Object.entries(CONSTANTS.EHR_SUPPORTED_SCOPES).map(([token, label]) => ({
    token: token,
    label: label,
    checked: selected.indexOf(token) !== -1,
  }));
}

// Friendly labels for a vendor's space-delimited supportedScopes string, for the list table.
function ehrVendorScopeLabels(selectedString) {
  return (selectedString || "")
    .split(/\s+/)
    .filter(Boolean)
    .map((token) => CONSTANTS.EHR_SUPPORTED_SCOPES[token])
    .filter(Boolean);
}

function readEhrVendorScopeCheckboxes() {
  return Array.from(document.querySelectorAll(".ehrVendorScopeCheckbox:checked"))
    .map((el) => el.value)
    .join(" ");
}

function buildEhrVendorScopeVersionOptions(current) {
  return Object.entries(CONSTANTS.EHR_SCOPE_VERSIONS).map(([value, label]) => ({
    value: value,
    label: label,
    selected: value === (current || "v1"),
  }));
}

// The label for a stored override's row id, for the list table.
function ehrQueryRowLabel(rowId) {
  const known = CONSTANTS.EHR_QUERY_ROWS.find((r) => r.id === rowId);
  return known ? known.label : `${rowId} (unknown row)`;
}

// Context for one t-ehr-vendor-query-override-row: the query-table rows to pick from
// (CONSTANTS.EHR_QUERY_ROWS) with `rowId` selected, the first when null. A stored id the table no
// longer has stays as its own option, marked unknown, so saving the form never moves its search
// onto another row; the server refuses it until the operator picks a row or removes it.
function ehrVendorQueryOverrideContext(rowId, query) {
  const rows = CONSTANTS.EHR_QUERY_ROWS.map((r) => ({ id: r.id, label: r.label, query: r.query }));
  if (rowId && !rows.some((r) => r.id === rowId)) {
    rows.unshift({ id: rowId, label: `${rowId} (unknown row)`, query: "none: this row no longer exists" });
  }
  const picked = rows.find((r) => r.id === rowId) || rows[0];
  return {
    options: rows.map((r) => ({ ...r, selected: r.id === picked.id })),
    query: query || "",
    defaultQuery: picked.query,
  };
}

function addEhrVendorQueryOverrideRow() {
  const row = Handlebars.compile(document.getElementById("t-ehr-vendor-query-override-row").innerHTML);
  document
    .getElementById("ehrVendorQueryOverrides")
    .insertAdjacentHTML("beforeend", row(ehrVendorQueryOverrideContext(null, "")));
}

function showEhrVendorQueryDefault(select) {
  select.closest(".ehrVendorQueryOverride").querySelector(".ehrVendorQueryDefault").textContent =
    select.selectedOptions[0].dataset.default;
}

// [{row, query}] from the override rows on the form, leaving out any whose search is blank.
function readEhrVendorQueryOverrides() {
  return Array.from(document.querySelectorAll("#ehrVendorQueryOverrides .ehrVendorQueryOverride"))
    .map((el) => ({
      row: el.querySelector(".ehrVendorQueryOverrideRow").value,
      query: el.querySelector(".ehrVendorQueryOverrideQuery").value.trim(),
    }))
    .filter((o) => o.query);
}

// ── Confidential client (JWK Set) settings, shared by the vendor form and the brand override ──

const EHR_CLIENT_TYPE_CONFIDENTIAL = "confidential";

// Options for the Client Type select. `inheritLabel` adds a first, empty option (the brand form's
// "use the vendor's setting"); without it the select starts on `current`, public when unset.
function ehrClientTypeOptions(current, inheritLabel) {
  const options = Object.entries(CONSTANTS.EHR_CLIENT_TYPES).map(([value, label]) => ({
    value: value,
    label: label,
    selected: value === (current || (inheritLabel === undefined ? "public" : "")),
  }));
  if (inheritLabel !== undefined) options.unshift({ value: "", label: inheritLabel, selected: !current });
  return options;
}

function ehrClientKeyRow(key) {
  return { ...key, createdLabel: new Date(key.created).toLocaleString() };
}

// Context for t-ehr-client-keys. `ownerPath` is the API path of the vendor or brand that owns the
// keys (ehr_vendors/<id> or ehr_brands/<id>). `saveFirst` names the record not created yet
// ("vendor" or "brand"): keys are added once it exists.
function ehrClientKeysPanel({ ownerPath, jwksUrl, keys, canEdit, visible, saveFirst }) {
  return {
    ownerPath: ownerPath,
    jwksUrl: jwksUrl,
    canEdit: !!canEdit,
    visible: !!visible,
    saveFirst: saveFirst || null,
    keys: (keys || []).map(ehrClientKeyRow),
    algOptions: Object.entries(CONSTANTS.EHR_CLIENT_KEY_ALGORITHMS).map(([value, label]) => ({ value, label })),
  };
}

function registerEhrClientKeyPartials() {
  Handlebars.registerPartial("ehrClientKeys", document.getElementById("t-ehr-client-keys").innerHTML);
  Handlebars.registerPartial("ehrClientKeyList", document.getElementById("t-ehr-client-key-list").innerHTML);
  Handlebars.registerPartial("ehrBrandModal", document.getElementById("t-ehr-brand-modal").innerHTML);
  Handlebars.registerPartial("ehrLocationModal", document.getElementById("t-ehr-location-modal").innerHTML);
}

function toggleEhrClientKeys(select) {
  const section = document.getElementById("ehrClientKeysSection");
  if (section) section.style.display = select.value === EHR_CLIENT_TYPE_CONFIDENTIAL ? "" : "none";
}

async function refreshEhrClientKeys(ownerPath) {
  const response = await apiRequest("GET", `${ownerPath}/client_keys`);
  if (!response || !response.ok) return;
  const keys = await response.json();
  const list = Handlebars.compile(document.getElementById("t-ehr-client-key-list").innerHTML);
  document.getElementById("ehrClientKeyList").innerHTML = list({
    ownerPath: ownerPath,
    canEdit: true,
    keys: keys.map(ehrClientKeyRow),
  });
}

async function generateEhrClientKey(ownerPath) {
  clearModalValidationErrors();
  const alg = document.getElementById("ehrClientKeyAlg").value;
  const response = await apiRequest("POST", `${ownerPath}/client_keys/generate`, { alg: alg });
  if (!response || !response.ok) return;
  const key = await response.json();
  // The only time the private key is ever sent: show it once, then forget it.
  const generated = Handlebars.compile(document.getElementById("t-ehr-client-key-generated").innerHTML);
  document.getElementById("ehrClientKeyGenerated").innerHTML = generated(key);
  await refreshEhrClientKeys(ownerPath);
}

async function importEhrClientKeys(ownerPath) {
  clearModalValidationErrors();
  const textarea = document.getElementById("ehrClientKeyImport");
  const jwks = textarea.value.trim();
  if (!jwks) return displayModalValidationError(["Paste a JWK Set first."]);
  const response = await apiRequest("POST", `${ownerPath}/client_keys/import`, { jwks: jwks });
  if (!response || !response.ok) return;
  textarea.value = "";
  await refreshEhrClientKeys(ownerPath);
}

async function importEhrClientPrivateKey(ownerPath) {
  clearModalValidationErrors();
  const textarea = document.getElementById("ehrClientKeyPrivateImport");
  const kidInput = document.getElementById("ehrClientKeyPrivateKid");
  const pem = textarea.value.trim();
  if (!pem) return displayModalValidationError(["Paste a private key (PEM or JWK) first."]);
  const response = await apiRequest(
    "POST",
    `${ownerPath}/client_keys/import_private`,
    { privateKey: pem, kid: kidInput.value.trim() || null },
    undefined,
    { sensitive: true }
  );
  if (!response || !response.ok) return;
  // Clear the key out of the page as soon as JHE has it.
  textarea.value = "";
  kidInput.value = "";
  await refreshEhrClientKeys(ownerPath);
}

async function removeEhrClientKey(ownerPath, keyId, kid) {
  if (
    !confirm(
      `Remove key ${kid}? Anything signing with it stops working once the EHR refreshes its copy ` +
        "of the JWK Set (up to 5 minutes). A private key JHE holds for it is deleted."
    )
  )
    return;
  clearModalValidationErrors();
  const response = await apiRequest("DELETE", `${ownerPath}/client_keys/${keyId}`);
  if (!response || !response.ok) return;
  await refreshEhrClientKeys(ownerPath);
}

function copyEhrClientText(text, button) {
  navigator.clipboard.writeText(text).then(() => {
    const label = button.textContent;
    button.textContent = "Copied";
    setTimeout(() => (button.textContent = label), 1500);
  });
}

// Brands and locations open in the EHRs crud modal in place of the vendor form, with
// `record: "brand" | "location"` in the route's params: a brand from its vendor's view (and back
// there), a location from its brand's view (and back there). Moving between them: the open modal
// must be fully hidden before nav() replaces the page, or its backdrop is left behind with nothing
// to remove it and the page stays blocked after the next modal closes.
async function hideCrudModalThen(route, params) {
  crudModal.hide();
  await new Promise((resolve) => setTimeout(resolve, 600)); // wait for the modal to hide
  await nav(route, params);
}

async function openEhrRecord(params) {
  await hideCrudModalThen("ehrs", params);
}

async function closeEhrBrand(vendorId) {
  await hideCrudModalThen("ehrs", { id: vendorId, read: true });
}

async function closeEhrLocation(brandId) {
  await hideCrudModalThen("ehrs", { record: "brand", id: brandId, read: true });
}

function nullIfBlank(id) {
  return document.getElementById(id).value.trim() || null;
}

function validateEhrBrandForm() {
  const errors = [];
  if (!nullIfBlank("ehrBrandName")) errors.push("Name is required.");
  if (!nullIfBlank("ehrBrandFhirBaseUrl")) errors.push("FHIR Base URL is required.");
  return errors;
}

function readEhrBrandForm() {
  return {
    name: nullIfBlank("ehrBrandName"),
    fhirBaseUrl: nullIfBlank("ehrBrandFhirBaseUrl"),
    fhirVersion: nullIfBlank("ehrBrandFhirVersion"),
    npiType2: nullIfBlank("ehrBrandNpi"),
    clientTypeOverride: document.getElementById("ehrClientType").value || null,
  };
}

// A new brand opens in its own view, where its locations are added: a brand without a location
// is not offered to patients.
async function createEhrBrand(vendorId) {
  clearModalValidationErrors();
  const errors = validateEhrBrandForm();
  if (errors.length) return displayModalValidationError(errors);
  const response = await apiRequest("POST", "ehr_brands", { vendor: vendorId, ...readEhrBrandForm() });
  if (!response || !response.ok) return;
  const brand = await response.json();
  await openEhrRecord({ record: "brand", id: brand.id, read: true });
}

async function updateEhrBrand(id, vendorId) {
  clearModalValidationErrors();
  const errors = validateEhrBrandForm();
  if (errors.length) return displayModalValidationError(errors);
  const response = await apiRequest("PATCH", `ehr_brands/${id}`, readEhrBrandForm());
  if (response && response.ok) await closeEhrBrand(vendorId);
}

async function deleteEhrBrand(id, vendorId) {
  if (await apiRequest("DELETE", `ehr_brands/${id}`)) await closeEhrBrand(vendorId);
}

function validateEhrLocationForm() {
  return nullIfBlank("ehrLocationName") ? [] : ["Name is required."];
}

function readEhrLocationForm() {
  return {
    name: nullIfBlank("ehrLocationName"),
    addressText: document.getElementById("ehrLocationAddressText").value.trim(),
    city: nullIfBlank("ehrLocationCity"),
    state: nullIfBlank("ehrLocationState"),
    postalCode: nullIfBlank("ehrLocationPostalCode"),
    country: nullIfBlank("ehrLocationCountry"),
  };
}

async function createEhrLocation(brandId) {
  clearModalValidationErrors();
  const errors = validateEhrLocationForm();
  if (errors.length) return displayModalValidationError(errors);
  const response = await apiRequest("POST", "ehr_brand_locations", { brand: brandId, ...readEhrLocationForm() });
  if (response && response.ok) await closeEhrLocation(brandId);
}

async function updateEhrLocation(id, brandId) {
  clearModalValidationErrors();
  const errors = validateEhrLocationForm();
  if (errors.length) return displayModalValidationError(errors);
  const response = await apiRequest("PATCH", `ehr_brand_locations/${id}`, readEhrLocationForm());
  if (response && response.ok) await closeEhrLocation(brandId);
}

async function deleteEhrLocation(id, brandId) {
  if (await apiRequest("DELETE", `ehr_brand_locations/${id}`)) await closeEhrLocation(brandId);
}

// The brand the modal shows: fetched, or for a new one its vendor (from the list already loaded).
async function loadEhrBrandRecord(queryParams, ehrVendors) {
  let brand;
  if (queryParams.create) {
    const vendorId = parseInt(queryParams.vendorId);
    let vendor = ehrVendors.find((v) => v.id === vendorId);
    if (!vendor) vendor = await (await apiRequest("GET", `ehr_vendors/${vendorId}`)).json();
    brand = { vendor: vendorId, vendorName: vendor.name, vendorClientType: vendor.clientType, locations: [] };
  } else {
    brand = await (await apiRequest("GET", `ehr_brands/${queryParams.id}`)).json();
  }
  const vendorLabel = CONSTANTS.EHR_CLIENT_TYPES[brand.vendorClientType] || brand.vendorClientType;
  brand.clientTypeOptions = ehrClientTypeOptions(brand.clientTypeOverride, `Use vendor setting (${vendorLabel})`);
  brand.clientKeysPanel = ehrClientKeysPanel({
    ownerPath: `ehr_brands/${brand.id}`,
    jwksUrl: brand.jwksUrl,
    keys: brand.clientKeys,
    canEdit: !!queryParams.update,
    visible: brand.clientTypeOverride === EHR_CLIENT_TYPE_CONFIDENTIAL,
    saveFirst: queryParams.create ? "brand" : null,
  });
  return brand;
}

// The location the modal shows: fetched, or for a new one its brand.
async function loadEhrLocationRecord(queryParams) {
  if (queryParams.create) {
    const brand = await (await apiRequest("GET", `ehr_brands/${queryParams.brandId}`)).json();
    return { brand: brand.id, brandName: brand.name, vendor: brand.vendor };
  }
  return await (await apiRequest("GET", `ehr_brand_locations/${queryParams.id}`)).json();
}

async function renderEhrVendors(queryParams) {
  const content = Handlebars.compile(
    document.getElementById("t-ehr-vendors").innerHTML
  );

  const ehrVendorsResponse = await apiRequest("GET", "ehr_vendors");
  const ehrVendorsPaginated = await ehrVendorsResponse.json();
  const ehrVendors = ehrVendorsPaginated.results.map((vendor) => ({
    ...vendor,
    scopeLabels: ehrVendorScopeLabels(vendor.supportedScopes),
    queryOverrideLabels: (vendor.queryOverrides || []).map((o) => ehrQueryRowLabel(o.row)),
    clientTypeLabel: CONSTANTS.EHR_CLIENT_TYPES[vendor.clientType] || vendor.clientType,
  }));
  let ehrVendorRecord = {};
  // `record` opens a brand or a location in the crud modal instead of a vendor form.
  const ehrBrandRecord = queryParams.record === "brand" ? await loadEhrBrandRecord(queryParams, ehrVendors) : null;
  const ehrLocationRecord = queryParams.record === "location" ? await loadEhrLocationRecord(queryParams) : null;

  if (!queryParams.record && (queryParams.read || queryParams.update || queryParams.delete)) {
    const ehrVendorRecordResponse = await apiRequest(
      "GET",
      `ehr_vendors/${queryParams.id}`
    );
    ehrVendorRecord = await ehrVendorRecordResponse.json();
  }

  ehrVendorRecord.scopeOptions = buildEhrVendorScopeOptions(ehrVendorRecord.supportedScopes);
  ehrVendorRecord.scopeVersionOptions = buildEhrVendorScopeVersionOptions(ehrVendorRecord.scopeVersion);
  ehrVendorRecord.queryOverrideRows = (ehrVendorRecord.queryOverrides || []).map((o) =>
    ehrVendorQueryOverrideContext(o.row, o.query)
  );
  Handlebars.registerPartial(
    "ehrVendorQueryOverrideRow",
    document.getElementById("t-ehr-vendor-query-override-row").innerHTML
  );
  ehrVendorRecord.clientTypeOptions = ehrClientTypeOptions(ehrVendorRecord.clientType);
  ehrVendorRecord.clientKeysPanel = ehrClientKeysPanel({
    ownerPath: `ehr_vendors/${ehrVendorRecord.id}`,
    jwksUrl: ehrVendorRecord.jwksUrl,
    keys: ehrVendorRecord.clientKeys,
    canEdit: !!queryParams.update,
    visible: ehrVendorRecord.clientType === EHR_CLIENT_TYPE_CONFIDENTIAL,
    saveFirst: queryParams.create ? "vendor" : null,
  });
  ehrVendorRecord.brands = (ehrVendorRecord.brands || []).map((brand) => ({
    ...brand,
    overrideLabel: brand.clientTypeOverride ? CONSTANTS.EHR_CLIENT_TYPES[brand.clientTypeOverride] : null,
  }));
  registerEhrClientKeyPartials();

  Handlebars.registerPartial(
    "crudButton",
    document.getElementById("t-crudButton").innerHTML
  );

  const renderParams = {
    ...queryParams,
    ehrVendors: ehrVendors,
    ehrVendorRecord: ehrVendorRecord,
    ehrBrandRecord: ehrBrandRecord,
    ehrLocationRecord: ehrLocationRecord,
    // The EHRs route is superuserOnly, so anyone who can reach this page can manage it.
    canManageEhrVendors: true,
  };

  return content(renderParams);
}

function validateEhrVendorForm() {
  const errors = [];
  const name = document.getElementById("ehrVendorName")?.value?.trim() || "";
  if (!name) errors.push("Name is required.");
  return errors;
}

function readEhrVendorForm() {
  return {
    name: document.getElementById("ehrVendorName").value || null,
    ehrClientId: document.getElementById("ehrVendorEhrClientId").value || null,
    supportedScopes: readEhrVendorScopeCheckboxes() || null,
    skipTypeChecklist: document.getElementById("ehrVendorSkipTypeChecklist").checked,
    extraScopes: document.getElementById("ehrVendorExtraScopes").value.trim().split(/\s+/).filter(Boolean).join(" "),
    scopeVersion: document.getElementById("ehrVendorScopeVersion").value,
    queryOverrides: readEhrVendorQueryOverrides(),
    clientType: document.getElementById("ehrClientType").value,
  };
}

async function createEhrVendor() {
  clearModalValidationErrors();
  const errors = validateEhrVendorForm();
  if (errors.length) return displayModalValidationError(errors);
  if (await apiRequest("POST", `ehr_vendors`, readEhrVendorForm()))
    await navReturnFromCrud();
}

async function updateEhrVendor(id) {
  clearModalValidationErrors();
  const errors = validateEhrVendorForm();
  if (errors.length) return displayModalValidationError(errors);
  const response = await apiRequest("PATCH", `ehr_vendors/${id}`, readEhrVendorForm());
  // apiRequest returns nothing after showing a 400's validation errors.
  if (response && response.ok) await navReturnFromCrud();
}

async function deleteEhrVendor(id) {
  if (await apiRequest("DELETE", `ehr_vendors/${id}`))
    await navReturnFromCrud();
}

// ────────────────────────────────────────────────────
// JheSettings
// ────────────────────────────────────────────────────

async function renderJheSettings(queryParams) {
  const content = Handlebars.compile(
    document.getElementById("t-jhe-settings").innerHTML
  );

  const jheSettingsResponse = await apiRequest("GET", "jhe_settings");
  const jheSettingsPaginated = await jheSettingsResponse.json();
  let jheSettingRecord = {};

  if (queryParams.read || queryParams.update || queryParams.delete) {
    const jheSettingRecordResponse = await apiRequest(
      "GET",
      `jhe_settings/${queryParams.id}`
    );
    jheSettingRecord = await jheSettingRecordResponse.json();
  }

  // Preselect the row's own type; without it the form showed "string" for every row, and an
  // edit that left the dropdown alone rewrote the row as a string.
  jheSettingRecord.valueTypeSelect = buildSelectOptions(
    CONSTANTS.JHE_SETTING_VALUE_TYPES,
    jheSettingRecord.valueType
  );

  Handlebars.registerPartial(
    "crudButton",
    document.getElementById("t-crudButton").innerHTML
  );

  const renderParams = {
    ...queryParams,
    jheSettings: jheSettingsPaginated.results,
    jheSettingRecord: jheSettingRecord,
    canManageJheSettings: true //await hasGlobalPermission("jhe_setting.manage"),
  };

  return content(renderParams);
}

async function createJheSetting() {
  const jheSettingRecord = {
    key: document.getElementById("jheSettingKey").value || null,
    valueType: document.getElementById("jheSettingValueType").value,
    value: document.getElementById("jheSettingValue").value || null,
  };
  if (await apiRequest("POST", `jhe_settings`, jheSettingRecord))
    await navReturnFromCrud();
}

async function updateJheSetting(id) {
  const jheSettingRecord = {
    key: document.getElementById("jheSettingKey").value || null,
    valueType: document.getElementById("jheSettingValueType").value,
    value: document.getElementById("jheSettingValue").value || null,
  };
  const response = await apiRequest("PATCH", `jhe_settings/${id}`, jheSettingRecord);
  // apiRequest returns nothing after it has shown a 400 in the modal banner.
  if (response && response.ok) await navReturnFromCrud();
}

async function deleteJheSetting(id) {
  if (await apiRequest("DELETE", `jhe_settings/${id}`)) await navReturnFromCrud();
}


// ────────────────────────────────────────────────────
// User Profile
// ────────────────────────────────────────────────────

// Holds the most recently generated Bearer token (and its expiry) so it survives
// the full-page re-render that generateBearerToken() triggers via navReload().
let lastGeneratedBearerToken = null;
let lastGeneratedBearerTokenExpires = null;

async function renderProfile(queryParams) {
  const content = Handlebars.compile(
    document.getElementById("t-profile").innerHTML
  );

  const profileResponse = await apiRequest("GET", "users/profile");
  const profile = await profileResponse.json();

  const practitionerClientsResponse = await apiRequest("GET", "practitioner_clients");
  const practitionerClientsPaginated = await practitionerClientsResponse.json();
  let practitionerClientRecord = {};

  if (queryParams.update || queryParams.delete) {
    const practitionerClientRecordResponse = await apiRequest(
      "GET",
      `practitioner_clients/${queryParams.id}`
    );
    practitionerClientRecord = await practitionerClientRecordResponse.json();
  }

  Handlebars.registerPartial(
    "crudButton",
    document.getElementById("t-crudButton").innerHTML
  );

  const renderParams = {
    ...queryParams,
    profile: profile,
    practitionerClients: practitionerClientsPaginated.results,
    practitionerClientRecord: practitionerClientRecord,
    bearerToken: lastGeneratedBearerToken,
    bearerTokenExpires: lastGeneratedBearerTokenExpires,
  };

  return content(renderParams);
}

async function createPractitionerClient() {
  const practitionerClientRecord = {
    label: document.getElementById("practitionerClientLabel").value || null,
  };
  if (await apiRequest("POST", `practitioner_clients`, practitionerClientRecord))
    await navReturnFromCrud();
}

async function updatePractitionerClient(id) {
  const practitionerClientRecord = {
    label: document.getElementById("practitionerClientLabel").value || null,
  };
  const response = await apiRequest("PATCH", `practitioner_clients/${id}`, practitionerClientRecord);
  if (response.ok) await navReturnFromCrud();
}

async function deletePractitionerClient(id) {
  if (await apiRequest("DELETE", `practitioner_clients/${id}`)) await navReturnFromCrud();
}

// Mints a Bearer token via the client-credentials grant, using the practitioner's first
// client credential. If they don't have one yet, silently creates a default one first.
async function generateBearerToken() {
  const practitionerClientsResponse = await apiRequest("GET", "practitioner_clients");
  if (!practitionerClientsResponse) return;
  const practitionerClientsPaginated = await practitionerClientsResponse.json();
  let apiKey = practitionerClientsPaginated.results[0]?.key;

  if (!apiKey) {
    const profileResponse = await apiRequest("GET", "users/profile");
    if (!profileResponse) return;
    const profile = await profileResponse.json();
    const createResponse = await apiRequest("POST", "practitioner_clients", {
      label: `User ${profile.id} Default Client`,
    });
    if (!createResponse) return;
    const created = await createResponse.json();
    apiKey = created.key;
  }

  const tokenResponse = await fetch("/o/token/", {
    method: "POST",
    headers: {
      Authorization: `Basic ${apiKey}`,
      "Content-Type": "application/x-www-form-urlencoded",
    },
    body: "grant_type=client_credentials",
  });
  const tokenData = await tokenResponse.json();
  lastGeneratedBearerToken = tokenData.access_token || JSON.stringify(tokenData);
  lastGeneratedBearerTokenExpires = tokenData.expires_in
    ? new Date(Date.now() + tokenData.expires_in * 1000).toLocaleString()
    : null;

  await navReload();
}

// Exchange the API key (base64 of client_id:client_secret, used as-is for HTTP Basic auth)
// for an access token via the client-credentials grant, and echo the full request/response
// into #testPractitonerApiKeyOutput so the practitioner can see a working example.
async function testPractitonerApiKey(apiKey) {
  const output = document.getElementById("testPractitonerApiKeyOutput");

  const requestText =
    "POST /o/token/\n" +
    `Authorization: Basic ${apiKey}\n` +
    "Content-Type: application/x-www-form-urlencoded\n" +
    "\n" +
    "grant_type=client_credentials\n";

  let responseText;
  try {
    const response = await fetch("/o/token/", {
      method: "POST",
      headers: {
        Authorization: `Basic ${apiKey}`,
        "Content-Type": "application/x-www-form-urlencoded",
      },
      body: "grant_type=client_credentials",
    });
    const raw = await response.text();
    let responseBody;
    try {
      responseBody = JSON.stringify(JSON.parse(raw), null, 2);
    } catch {
      responseBody = raw;
    }
    responseText = `HTTP ${response.status} ${response.statusText}\n\n${responseBody}`;
  } catch (error) {
    responseText = `Error: ${error}`;
  }

  output.textContent = `${requestText}\n${responseText}`;
}



// ────────────────────────────────────────────────────
// Dev and Debug
// ────────────────────────────────────────────────────

// add an event listener to the window that watches for url changes
// window.onpopstate = locationHandler;
// call the urlLocationHandler function to handle the initial url
// window.route = route;
// call the urlLocationHandler function to handle the initial url
// locationHandler();

function renderDebug() {
  const content = Handlebars.compile(
    document.getElementById("t-debug").innerHTML,
  );
  return content({});
}

function debugGetUser() {
  userManager
    .getUser()
    .then((user) => {
      document.getElementById("debugAuthOut").innerHTML =
        "userManager: " + JSON.stringify(user, null, 2);
    })
    .catch((err) => {
      console.error(err);
    });
}

function debugRemoveUser() {
  userManager
    .removeUser()
    .then(() => {
      document.getElementById("debugAuthOut").innerHTML =
        "userManager: user removed";
    })
    .catch((err) => {
      console.error(err);
    });
}

function debugRedirectSignin() {
  userManager
    .signinRedirect()
    .then((user) => {
      document.getElementById("debugAuthOut").innerHTML =
        "userManager: " + JSON.stringify(user, null, 2);
    })
    .catch((err) => {
      console.error(err);
    });
}

let debugPatientToken;
let debugErrorTimer;

function hideDebugError() {
  const el = document.getElementById("debugErrorMessage");
  if (!el) return;
  el.style.display = "none";
  el.textContent = "";
}

function showDebugError(message) {
  const el = document.getElementById("debugErrorMessage");
  if (!el) return;
  if (!message) {
    hideDebugError();
    return;
  }
  el.textContent = message;
  el.style.display = "block";
  el.scrollIntoView({ behavior: "smooth", block: "center" });
  if (debugErrorTimer) {
    clearTimeout(debugErrorTimer);
  }
  debugErrorTimer = setTimeout(() => {
    hideDebugError();
    debugErrorTimer = null;
  }, 8000);
}

function normalizeHtmlError(html) {
  if (typeof DOMParser === "undefined") return null;
  try {
    const parser = new DOMParser();
    const doc = parser.parseFromString(html, "text/html");
    if (!doc) return null;

    const textValue = (selector) =>
      doc.querySelector(selector)?.textContent?.trim().replace(/\s+/g, " ");

    const parts = [
      textValue("title"),
      textValue("h1"),
      textValue("pre.exception_value"),
    ].filter(Boolean);
    if (parts.length) {
      return parts.join(" — ");
    }

    const bodyText = doc.body?.textContent?.trim();
    if (bodyText) {
      return bodyText.replace(/\s+/g, " ").slice(0, 800);
    }
  } catch (err) {
    console.warn("Failed to parse HTML error payload", err);
  }
  return null;
}

function isHtmlPayload(value) {
  return (
    typeof value === "string" &&
    value.trim().startsWith("<") &&
    /<\/?html/i.test(value)
  );
}

async function readResponsePayload(response) {
  const text = await response.text();
  if (!text) {
    return null;
  }
  const trimmed = text.trim();
  if (!trimmed) {
    return null;
  }
  try {
    return JSON.parse(trimmed);
  } catch {
    return trimmed;
  }
}

async function debugGetPatientTokenFromCode() {
  showDebugError();
  try {

    const invitationCode = document.getElementById(
      "debugPasteInvitationCode",
    ).value;

    // Split on _"
    const { host, token } = parseInvitationCode(invitationCode);

    const invitationResponse = await fetch(`http://${host}${API_PATH}/invitation/${token}`, {
      method: "POST",
      headers: {
        "Cache-Control": "no-cache",
      },
    });

    const grant = await readResponsePayload(invitationResponse);

    document.getElementById("debugGrantPayload").value = JSON.stringify(
      grant,
      null,
      2,
    );

    grant.grant["code_verifier"] = btoa(token).replace(/=/g, '');

    const formData = new URLSearchParams(grant.grant).toString();
    console.log("Exchanging code for token with form data: ", formData);
    const response = await fetch(grant.token_endpoint, {
      method: "POST",
      headers: {
        "Content-Type": "application/x-www-form-urlencoded",
        "Cache-Control": "no-cache",
      },
      body: formData,
    });
    const tokens = await readResponsePayload(response);
    if (!response.ok) {
      showDebugError(
        getFormattedError(tokens, `${response.status} ${response.statusText}`)
      );
      return;
    }
    if (typeof tokens !== "object") {
      showDebugError(`Expected JSON token response but got: ${tokens}`);
      return;
    }
    setDebugPatientToken(tokens?.access_token);
    document.getElementById("debugPatientTokenOut").innerHTML = JSON.stringify(
      tokens,
      null,
      2
    );
  } catch (error) {
    showDebugError(error.message || "Failed to fetch token");
  }
}

function getFormattedError(payload, fallback) {
  if (!payload) return fallback;
  if (typeof payload === "string") {
    if (isHtmlPayload(payload)) {
      const htmlSummary = normalizeHtmlError(payload);
      if (htmlSummary) {
        return htmlSummary;
      }
    }
    const trimmed = payload.trim();
    return trimmed || fallback;
  }
  if (payload.error_description) return payload.error_description;
  if (payload.detail) return payload.detail;
  if (payload.message) return payload.message;
  return JSON.stringify(payload);
}

function getDebugPatientToken(accessToken) {
  if (accessToken) {
    debugPatientToken = accessToken;
    document.getElementById("debugPatientToken").innerHTML =
      `Client Token: ${debugPatientToken}`;
  } else {
    debugPatientToken = null;
    document.getElementById("debugPatientToken").innerHTML =
      `Client Token: None`;
  }
}

function setDebugPatientToken(accessToken) {
  if (accessToken) {
    debugPatientToken = accessToken;
    document.getElementById(
      "debugPatientToken"
    ).innerHTML = `Client Token: ${debugPatientToken}`;
  } else {
    debugPatientToken = null;
    document.getElementById(
      "debugPatientToken"
    ).innerHTML = `Client Token: None`;
  }
}

async function debugGetUserProfile() {
  showDebugError();
  try {
    const response = await fetch(`${API_PATH}/users/profile`, {
      headers: {
        "Cache-Control": "no-cache",
        Authorization: `Bearer ${debugPatientToken}`,
      },
    });
    const out = await readResponsePayload(response);
    if (!response.ok) {
      showDebugError(
        getFormattedError(out, `${response.status} ${response.statusText}`)
      );
      return;
    }
    document.getElementById("debugUserProfileOut").innerHTML = JSON.stringify(
      out,
      null,
      2
    );
  } catch (error) {
    showDebugError(error.message || "Failed to fetch profile");
  }
}

async function debugGetPendingPatientConsents() {
  showDebugError();
  try {
    const response = await fetch(
      document.getElementById("debugPendingPatientConsentsUrl").value,
      {
        headers: {
          "Cache-Control": "no-cache",
          Authorization: `Bearer ${debugPatientToken}`,
        },
      }
    );
    const out = await readResponsePayload(response);
    if (!response.ok) {
      showDebugError(
        getFormattedError(out, `${response.status} ${response.statusText}`)
      );
      return;
    }
    document.getElementById("debugPendingPatientConsentsOut").innerHTML =
      JSON.stringify(out, null, 2);
  } catch (error) {
    showDebugError(error.message || "Failed to fetch consents");
  }
}

async function debugDoPatientConsents() {
  showDebugError();
  const method = document.getElementById("debugPatientConsentsMethod").value;
  const headers = {
    "Cache-Control": "no-cache",
    Authorization: `Bearer ${debugPatientToken}`,
  };
  let body;
  if (method !== "GET") {
    headers["Content-Type"] = "application/json";
    body = document.getElementById("debugPatientConsentsPayload").value;
  }
  try {
    const response = await fetch(
      document.getElementById("debugPatientConsentsUrl").value,
      {
        method: method,
        headers: headers,
        body: body,
      }
    );
    const out = await readResponsePayload(response);
    if (!response.ok) {
      showDebugError(
        getFormattedError(out, `${response.status} ${response.statusText}`)
      );
      return;
    }
    document.getElementById("debugPatientConsentsOut").innerHTML =
      JSON.stringify(out, null, 2);
  } catch (error) {
    showDebugError(error.message || "Failed to save consents");
  }
}

async function debugDoObservations() {
  showDebugError();
  const method = document.getElementById("debugObservationsMethod").value;
  const headers = {
    "Cache-Control": "no-cache",
  };
  let body;
  if (method !== "GET") {
    headers["Content-Type"] = "application/json";
    body = document.getElementById("debugObservationsPayload").value;
  }
  try {
    const response = await fetch(
      document.getElementById("debugObservationsUrl").value,
      {
        method: method,
        headers: headers,
        body: body,
      }
    );
    const out = await readResponsePayload(response);
    if (!response.ok) {
      showDebugError(
        getFormattedError(out, `${response.status} ${response.statusText}`)
      );
      return;
    }
    document.getElementById("debugObservationsOut").innerHTML = JSON.stringify(
      out,
      null,
      2
    );
  } catch (error) {
    showDebugError(error.message || "Failed to fetch observations");
  }
}

let iconPreviewTimeout;

function previewIcon(input) {
  if (iconPreviewTimeout) {
    clearTimeout(iconPreviewTimeout);
  }

  const previewContainer = document.getElementById("iconPreview");
  const url = input.value.trim();

  previewContainer.innerHTML = "";
  clearModalValidationErrors();

  if (!url) {
    previewContainer.innerHTML = `
      <div class="text-center text-muted" style="height: 100%; line-height: 46px;">
        <i class="bi bi-image"></i>
      </div>`;
    return;
  }

  previewContainer.innerHTML = `
    <div class="text-center text-muted" style="height: 100%; line-height: 46px;">
      <i class="bi bi-arrow-repeat"></i>
    </div>`;

  iconPreviewTimeout = setTimeout(() => {
    const img = document.createElement("img");
    img.src = url;
    img.alt = "Icon";
    img.style.cssText = "width: 100%; height: 100%; object-fit: cover;";

    const errorDiv = document.createElement("div");
    errorDiv.className = "text-center text-muted";
    errorDiv.style.cssText = "display: none; height: 100%; line-height: 46px;";
    errorDiv.innerHTML = '<i class="bi bi-exclamation-triangle"></i>';

    img.onerror = () => {
      img.style.display = "none";
      errorDiv.style.display = "block";
      displayModalValidationError([
        "Unable to load image from URL. Please check the URL and try again.",
      ]);
    };

    img.onload = () => {
      errorDiv.style.display = "none";
      clearModalValidationErrors();
    };

    previewContainer.innerHTML = "";
    previewContainer.appendChild(img);
    previewContainer.appendChild(errorDiv);
  }, 400);
}
