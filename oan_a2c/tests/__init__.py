import functools

import frappe

_INSTALLED = False


def _install_test_db_guards():
	global _INSTALLED
	if _INSTALLED:
		return
	_INSTALLED = True

	# Frappe refuses to create more than 60 Users an hour. The savepoints below keep every test's
	# users, so a full run would hit that and fail setUpClass with "Throttled".
	import frappe.core.doctype.user.user as _user

	_user.throttle_user_creation = lambda: None

	# Keep test transactions uncommitted while scoping error-handler rollbacks
	# (`frappe.db.rollback()`) to the failing endpoint call (or last test commit)
	# instead of wiping out uncommitted `setUpClass` / `setUp` / test fixtures.
	_sp_name = "__oan_test_commit"
	_has_sp = [False]
	_sp_stack = []
	_sp_seq = [0]
	_orig_rollback = frappe.db.rollback

	def _test_commit():
		frappe.db.savepoint(_sp_name)
		_has_sp[0] = True

	def _test_rollback(*, save_point=None, chain=False):
		if save_point is not None:
			return _orig_rollback(save_point=save_point, chain=chain)
		if _sp_stack:
			return _orig_rollback(save_point=_sp_stack[-1])
		if _has_sp[0]:
			return _orig_rollback(save_point=_sp_name)
		return None

	frappe.db.commit = _test_commit
	frappe.db.rollback = _test_rollback

	import oan_auth_service.api.utils as _auth_utils

	_orig_handle = _auth_utils.handle_api_errors

	def _test_handle_api_errors(func):
		wrapped = _orig_handle(func)

		@functools.wraps(func)
		def inner(*args, **kwargs):
			_sp_seq[0] += 1
			sp = f"__oan_api_{_sp_seq[0]}"
			frappe.db.savepoint(sp)
			_sp_stack.append(sp)
			frappe.local.message_log = []
			try:
				return wrapped(*args, **kwargs)
			finally:
				_sp_stack.pop()

		return inner

	_auth_utils.handle_api_errors = _test_handle_api_errors


def before_tests():
	_install_test_db_guards()


if getattr(frappe.flags, "in_test", False):
	_install_test_db_guards()
