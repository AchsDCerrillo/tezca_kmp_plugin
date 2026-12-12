package com.acme.gym.feature.userprofile.platform

import java.util.UUID

expect fun platformName(): String

fun newId(): String = UUID.randomUUID().toString()
