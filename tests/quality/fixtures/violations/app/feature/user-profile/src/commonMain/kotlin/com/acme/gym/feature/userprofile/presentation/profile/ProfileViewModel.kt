package com.acme.gym.feature.userprofile.presentation.profile

import androidx.lifecycle.ViewModel
import com.acme.gym.feature.userprofile.data.remote.ProfileDto
import com.acme.gym.feature.userprofile.domain.repository.ProfileRepository

internal class ProfileViewModel(
    private val repository: ProfileRepository,
) : ViewModel() {
    var last: ProfileDto? = null
}
