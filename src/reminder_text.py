"""The prompt of a task that reminds its owner of something."""

# Read on its own when the task runs, "Check the oven" looks like an order to do it.
REMINDER_TASK = 'It is time to remind the user of this:'


def reminder_task_prompt(about):
    return (f'{REMINDER_TASK} {about}\n'
            'Write the reminder to them in one short line. Do not do it for them and do not set another '
            'reminder. Look something up only when the reminder asks for information.')
